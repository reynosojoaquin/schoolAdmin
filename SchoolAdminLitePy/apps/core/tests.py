import shutil
import tempfile
import base64
from datetime import date
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth.models import Permission, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from .cafeteria.services import open_inventory_cut
from .forms import AdministrativeEmployeeForm, CafeProductForm, StudentTransferForm
from .models import (
    AdministrativeEmployee,
    Attendance,
    CafeCategory,
    CafeInventoryMovement,
    CafeLocation,
    CafeMovement,
    CafeProduct,
    CafeStockBalance,
    CafeSupplier,
    City,
    Competency,
    Course,
    EmployeePosition,
    EmployeeType,
    Enrollment,
    Grade,
    GuidanceCase,
    Nationality,
    Province,
    RegistryReportConfiguration,
    Section,
    Student,
    Subject,
    SubjectCompetency,
    SystemConfiguration,
    Teacher,
    TeachingAssignment,
)
from .report_pdfs import (
    _attendance_counts,
    _is_failing_grade,
    _periodic_table,
    _reportlab,
    _signature_block,
    _report_subjects,
    _subject_grade_matrix,
    build_final_act_pdf,
    build_guidance_case_pdf,
    build_periodic_report_pdf,
    build_rcf_reports_pdf,
)


TEST_MEDIA_ROOT = tempfile.mkdtemp()


class CafeInventoryTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("cafe-admin", "cafe@example.com", "password")
        self.client.force_login(self.admin)
        self.category = CafeCategory.objects.create(name="Bebidas")
        self.supplier = CafeSupplier.objects.create(name="Distribuidora Central")
        self.product = CafeProduct.objects.create(
            name="Jugo",
            category=self.category,
            purchase_price=Decimal("3.50"),
            sale_price=Decimal("5.00"),
            minimum_stock=7,
        )

    def test_legacy_movement_entry_redirects_to_new_inventory_workflows(self):
        purchase_response = self.client.get(reverse("core:cafe_movement_create"))
        self.assertRedirects(purchase_response, reverse("core:cafe_purchase_create"))

        sale_response = self.client.post(
            reverse("core:cafe_movement_create"),
            {
                "product": self.product.pk,
                "movement_type": CafeMovement.TYPE_SALE,
                "quantity": 4,
                "date": date.today().isoformat(),
            },
        )
        self.assertRedirects(sale_response, reverse("core:cafe_cut_list"))

        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 0)
        self.assertFalse(CafeMovement.objects.exists())

    def test_inventory_dashboard_shows_navigation_metrics_and_empty_states(self):
        self.product.stock_quantity = 8
        self.product.save(update_fields=["stock_quantity"])
        response = self.client.get(reverse("core:cafe_report"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'aria-label="Secciones de cafeteria"')
        self.assertContains(response, "Control de inventario")
        self.assertContains(response, "Artículos de inventario")
        self.assertContains(response, "Todo en orden")
        self.assertContains(response, "Aun no hay actividad de inventario en este periodo")
        self.assertContains(response, "Costo de consumo")

    def test_inventory_dashboard_handles_invalid_date_filter(self):
        response = self.client.get(reverse("core:cafe_report"), {"date_from": "invalid"})

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["filters_valid"])
        self.assertEqual(response.context["movements_count"], 0)

    def test_legacy_movement_form_redirects_to_inventory_purchase_workflow(self):
        response = self.client.get(reverse("core:cafe_movement_create"))

        self.assertRedirects(response, reverse("core:cafe_purchase_create"))

    def test_printable_inventory_cut_sheet_lists_all_active_products_and_print_controls(self):
        inactive_product = CafeProduct.objects.create(
            name="Producto inactivo",
            category=self.category,
            active=False,
        )
        sale_supply = CafeProduct.objects.create(
            name="Vaso para venta",
            category=self.category,
            is_sale_consumable=True,
        )

        response = self.client.get(reverse("core:cafe_sales_sheet"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Hoja de corte de inventario")
        self.assertContains(response, "Conteo físico")
        self.assertContains(response, "Imprimir hoja")
        self.assertContains(response, "Hoja de corte")
        self.assertContains(response, reverse("core:cafe_sales_sheet"))
        self.assertContains(response, self.product.name)
        self.assertNotContains(response, inactive_product.name)
        self.assertContains(response, sale_supply.name)
        self.assertContains(response, reverse("core:cafe_cut_list"))
        self.assertContains(response, "sin modificar las existencias del sistema")

    def test_sales_supplies_are_consumed_in_cut_and_costed_without_sales_revenue(self):
        supply = CafeProduct.objects.create(
            name="Vasos desechables",
            category=self.category,
            unit="vasos",
            purchase_price=Decimal("2.50"),
            is_sale_consumable=True,
            stock_quantity=5,
        )
        inventory_response = self.client.get(reverse("core:cafe_product_list"))
        self.assertContains(inventory_response, "Material gastable para ventas")
        location = CafeLocation.objects.get(is_default=True)
        cut = open_inventory_cut(location_id=location.pk, opened_by=self.admin)
        open_cut_response = self.client.get(
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk})
        )
        self.assertContains(open_cut_response, "Materiales gastables usados en ventas")

        response = self.client.post(
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk}),
            {
                "action": "record_sale_consumption",
                "product": supply.pk,
                "quantity": "2",
                "notes": "Vasos usados con bebidas",
            },
        )

        self.assertRedirects(
            response,
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk}),
        )
        self.assertEqual(
            CafeStockBalance.objects.get(product=supply, location=location).quantity,
            Decimal("3.000"),
        )
        movement = CafeInventoryMovement.objects.get(
            product=supply,
            movement_type=CafeInventoryMovement.TYPE_SALE_USE,
        )
        self.assertEqual(movement.quantity_delta, Decimal("-2.000"))

        response = self.client.post(
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk}),
            {
                "action": "save_counts",
                f"product_{self.product.pk}": "0",
                f"product_{supply.pk}": "3",
            },
        )
        self.assertRedirects(
            response,
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk}),
        )
        self.client.post(
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk}),
            {
                "action": "save_revenue",
                "cash_amount": "20.00",
                "card_amount": "0.00",
                "other_amount": "0.00",
                "notes": "",
            },
        )
        response = self.client.post(
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk}),
            {"action": "close_cut"},
        )
        self.assertRedirects(
            response,
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk}),
        )

        line = cut.lines.get(product=supply)
        self.assertEqual(line.sales_consumption_quantity, Decimal("2.000"))
        self.assertEqual(line.period_cost, Decimal("5.00"))
        report_response = self.client.get(reverse("core:cafe_report"))
        self.assertEqual(report_response.context["sales_total"], Decimal("20.00"))
        self.assertEqual(report_response.context["period_cost"], Decimal("5.00"))
        self.assertEqual(report_response.context["gross_profit"], Decimal("15.00"))
        self.assertEqual(
            report_response.context["sales_consumption_cost"], Decimal("5.00")
        )
        self.assertContains(report_response, "Vasos desechables")
        cut_response = self.client.get(
            reverse("core:cafe_cut_detail", kwargs={"pk": cut.pk})
        )
        self.assertContains(cut_response, "2 vasos")
        self.assertContains(cut_response, "Costo unitario")
        self.assertContains(cut_response, "RD$ 2,50")
        self.assertContains(cut_response, "RD$ 5,00")
        self.assertContains(cut_response, "Imprimir resultados")
        print_response = self.client.get(
            reverse("core:cafe_cut_print", kwargs={"pk": cut.pk})
        )
        self.assertEqual(print_response.status_code, 200)
        self.assertContains(print_response, "Resultados del corte de inventario")
        self.assertContains(print_response, "Costo unitario")
        self.assertContains(print_response, "RD$ 2,50")
        self.assertContains(print_response, "Utilidad bruta")
        self.assertContains(print_response, "Total esperado")

    def test_sale_consumable_product_form_rejects_sale_price(self):
        form = CafeProductForm(
            data={
                "name": "Servilleta",
                "category": self.category.pk,
                "unit": "unidad",
                "purchase_price": "1.00",
                "sale_price": "2.00",
                "is_sale_consumable": "on",
                "minimum_stock": "0",
                "active": "on",
                "notes": "",
            }
        )

        self.assertFalse(form.is_valid())
        self.assertIn("sale_price", form.errors)

    def test_sale_consumable_option_is_visible_when_creating_product(self):
        response = self.client.get(reverse("core:cafe_product_create"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            'name="is_sale_consumable" class="form-check-input"',
        )
        self.assertContains(response, "Material gastable usado en ventas")

    def test_product_unit_is_a_select_with_common_measurements(self):
        response = self.client.get(reverse("core:cafe_product_create"))

        self.assertContains(response, '<select name="unit"')
        self.assertContains(response, 'value="paquete">Paquete</option>')
        self.assertContains(response, 'value="libra">Libra</option>')
        self.assertContains(response, 'value="galon">Galón</option>')

        product = CafeProduct.objects.create(
            name="Material con unidad antigua",
            category=self.category,
            unit="vasos",
        )
        form = CafeProductForm(instance=product)
        self.assertIn(("vasos", "vasos"), form.fields["unit"].choices)

    def test_legacy_sale_submission_does_not_change_stock(self):
        CafeMovement.objects.create(
            product=self.product,
            movement_type=CafeMovement.TYPE_PURCHASE,
            quantity=5,
            unit_value=Decimal("3.50"),
            supplier=self.supplier,
        )

        response = self.client.post(
            reverse("core:cafe_movement_create"),
            {
                "product": self.product.pk,
                "movement_type": CafeMovement.TYPE_SALE,
                "quantity": 6,
                "unit_value": "5.00",
                "date": date.today().isoformat(),
            },
        )

        self.assertRedirects(response, reverse("core:cafe_cut_list"))
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock_quantity, 5)
        self.assertEqual(CafeMovement.objects.count(), 1)

    def test_cafeteria_permission_is_separate_from_other_admin_modules(self):
        user = User.objects.create_user("cafe-worker", password="password")
        permission = Permission.objects.get(codename="manage_cafeteria", content_type__app_label="core")
        user.user_permissions.add(permission)
        self.client.force_login(user)

        cafe_response = self.client.get(reverse("core:cafe_product_list"))
        self.assertEqual(cafe_response.status_code, 200)
        self.assertContains(cafe_response, reverse("core:cafe_report"))
        self.assertEqual(self.client.get(reverse("core:expense_list")).status_code, 403)

    def test_report_rejects_reversed_date_range(self):
        response = self.client.get(
            reverse("core:cafe_report"),
            {"date_from": "2026-11-20", "date_to": "2026-11-01"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["filters_valid"])
        self.assertTrue(response.context["filter_form"].non_field_errors())


@override_settings(MEDIA_ROOT=TEST_MEDIA_ROOT)
class SystemConfigurationTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TEST_MEDIA_ROOT, ignore_errors=True)

    def test_login_displays_default_logo_and_session_label(self):
        response = self.client.get(reverse("core:login"))

        self.assertContains(response, "logo-centro-default")
        self.assertContains(response, "Iniciar sesi&oacute;n", html=True)

    def test_only_system_managers_can_update_branding(self):
        regular_user = User.objects.create_user("regular", password="test-password")
        self.client.force_login(regular_user)
        self.assertEqual(self.client.get(reverse("core:system_configuration")).status_code, 403)

        admin = User.objects.create_superuser("admin", "admin@example.com", "test-password")
        self.client.force_login(admin)
        response = self.client.post(
            reverse("core:system_configuration"),
            {
                "institution_name": "Centro Educativo de Prueba",
                "current_school_year": "2026-2027",
                "logo": SimpleUploadedFile("logo.png", b"fake-png-content", content_type="image/png"),
            },
        )

        self.assertRedirects(response, reverse("core:system_configuration"))
        configuration = SystemConfiguration.objects.get(pk=1)
        self.assertEqual(configuration.institution_name, "Centro Educativo de Prueba")
        self.assertTrue(configuration.logo.name.startswith("branding/logo"))

    def test_authenticated_layout_uses_configured_logo(self):
        admin = User.objects.create_superuser("admin", "admin@example.com", "test-password")
        SystemConfiguration.objects.create(
            logo=SimpleUploadedFile("custom-logo.jpg", b"fake-jpg-content", content_type="image/jpeg")
        )
        self.client.force_login(admin)

        response = self.client.get(reverse("core:dashboard"))

        self.assertContains(response, "/media/branding/custom-logo.jpg")
        self.assertContains(response, reverse("core:system_configuration"))


class RegistryReportCustomizationTests(TestCase):
    def setUp(self):
        self.school_year = "2026-2027"
        self.admin = User.objects.create_superuser("report-admin", "reports@example.com", "password")
        self.client.force_login(self.admin)
        configuration = SystemConfiguration.get_solo()
        configuration.current_school_year = self.school_year
        configuration.save(update_fields=["current_school_year"])
        self.course = Course.objects.create(name="Reporte 1ro")
        self.section = Section.objects.create(course=self.course, name="A", school_year=self.school_year)
        self.student = Student.objects.create(first_name="Ana", last_name="Prueba")
        self.enrollment = Enrollment.objects.create(
            student=self.student,
            course=self.course,
            section=self.section,
            school_year=self.school_year,
        )
        Subject.objects.create(section=self.section, name="Lengua Espanola")

    def test_report_page_displays_personalization_fields(self):
        response = self.client.get(reverse("core:registry_reports"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Personalizacion del reporte")
        self.assertContains(response, 'name="center_name"')
        self.assertContains(response, 'name="annual_phrase"')
        self.assertContains(response, 'name="report_logo"')
        self.assertContains(response, 'name="remove_report_logo"')
        self.assertContains(response, 'name="teacher_signature"')
        self.assertContains(response, 'name="director_signature"')
        self.assertContains(response, 'name="center_seal"')
        self.assertContains(response, 'name="remove_center_seal"')
        self.assertContains(response, "Vista previa del nuevo logo")
        self.assertContains(response, 'id="report-logo-preview-image"')
        self.assertContains(response, "reloadForSection")

    def test_report_students_are_filtered_by_selected_section(self):
        other_section = Section.objects.create(course=self.course, name="B", school_year=self.school_year)
        other_student = Student.objects.create(first_name="Berta", last_name="Otra")
        Enrollment.objects.create(
            student=other_student,
            course=self.course,
            section=other_section,
            school_year=self.school_year,
        )

        response = self.client.get(reverse("core:section_students_options"), {"section": self.section.pk})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["students"], [{"id": self.student.pk, "text": str(self.student)}])

        response = self.client.get(
            reverse("core:registry_reports"),
            {
                "section": self.section.pk,
                "report_type": "rcf",
                "scope": "student",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["form"].fields["student"].queryset), [self.student])
        self.assertEqual(response.context["form"].initial["report_type"], "rcf")
        self.assertEqual(response.context["form"].initial["scope"], "student")

        response = self.client.post(
            reverse("core:registry_reports"),
            {
                "report_type": "periodic",
                "section": self.section.pk,
                "scope": "student",
                "student": other_student.pk,
                "school_year": self.school_year,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors["student"])

    def test_report_saves_phrase_for_course_and_school_year(self):
        response = self.client.post(
            reverse("core:registry_reports"),
            {
                "report_type": "periodic",
                "section": self.section.pk,
                "scope": "group",
                "annual_phrase": "Aprender para transformar",
                "center_name": "Centro Educativo Personalizado",
                "school_year": self.school_year,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        configuration = RegistryReportConfiguration.objects.get(course=self.course, school_year=self.school_year)
        self.assertEqual(configuration.annual_phrase, "Aprender para transformar")
        self.assertEqual(configuration.center_name, "Centro Educativo Personalizado")

    def test_final_act_is_always_collective_and_does_not_require_student(self):
        response = self.client.post(
            reverse("core:registry_reports"),
            {
                "report_type": "final_act",
                "section": self.section.pk,
                "scope": "student",
                "student": "",
                "school_year": self.school_year,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")

    def test_rcf_can_be_generated_for_the_whole_section(self):
        second_student = Student.objects.create(first_name="Berta", last_name="Colectiva")
        Enrollment.objects.create(
            student=second_student,
            course=self.course,
            section=self.section,
            school_year=self.school_year,
        )

        response = self.client.post(
            reverse("core:registry_reports"),
            {
                "report_type": "rcf",
                "section": self.section.pk,
                "scope": "group",
                "student": "",
                "school_year": self.school_year,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn("rcf_colectivo", response["Content-Disposition"])

    def test_report_saves_uploaded_course_logo(self):
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        response = self.client.post(
            reverse("core:registry_reports"),
            {
                "report_type": "periodic",
                "section": self.section.pk,
                "scope": "group",
                "annual_phrase": "Logo de prueba",
                "school_year": self.school_year,
                "report_logo": SimpleUploadedFile("grado.png", png, content_type="image/png"),
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        configuration = RegistryReportConfiguration.objects.get(course=self.course, school_year=self.school_year)
        self.assertTrue(configuration.logo.name.startswith("registry_reports/grado"))

    def test_logo_can_be_saved_and_previewed_before_generating_pdf(self):
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        response = self.client.post(
            reverse("core:registry_reports"),
            {
                "report_type": "periodic",
                "section": self.section.pk,
                "scope": "group",
                "annual_phrase": "Logo visible",
                "school_year": self.school_year,
                "report_logo": SimpleUploadedFile("vista.png", png, content_type="image/png"),
                "action": "save_configuration",
            },
        )

        self.assertRedirects(response, f"{reverse('core:registry_reports')}?section={self.section.pk}")
        response = self.client.get(response.url)
        self.assertContains(response, "Logo del grado guardado actualmente")
        self.assertContains(response, "/media/registry_reports/vista")

    def test_digital_signatures_can_be_saved_for_reports(self):
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        response = self.client.post(
            reverse("core:registry_reports"),
            {
                "report_type": "periodic",
                "section": self.section.pk,
                "scope": "group",
                "school_year": self.school_year,
                "teacher_signature": SimpleUploadedFile("maestro.png", png, content_type="image/png"),
                "director_signature": SimpleUploadedFile("director.png", png, content_type="image/png"),
                "action": "save_configuration",
            },
        )

        self.assertRedirects(response, f"{reverse('core:registry_reports')}?section={self.section.pk}")
        self.section.refresh_from_db()
        self.assertTrue(self.section.teacher_signature.name.startswith("registry_reports/signatures/maestro"))
        configuration = RegistryReportConfiguration.objects.get(course=self.course, school_year=self.school_year)
        self.assertTrue(configuration.director_signature.name.startswith("registry_reports/signatures/director"))

    def test_teacher_signatures_are_saved_and_used_per_section(self):
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        section_b = Section.objects.create(course=self.course, name="B", school_year=self.school_year)
        student_b = Student.objects.create(first_name="Berta", last_name="Seccion")
        enrollment_b = Enrollment.objects.create(
            student=student_b,
            course=self.course,
            section=section_b,
            school_year=self.school_year,
        )
        Subject.objects.create(section=section_b, name="Lengua Espanola")

        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            for section, filename in ((self.section, "maestro-a.png"), (section_b, "maestro-b.png")):
                response = self.client.post(
                    reverse("core:registry_reports"),
                    {
                        "report_type": "periodic",
                        "section": section.pk,
                        "scope": "group",
                        "school_year": self.school_year,
                        "teacher_signature": SimpleUploadedFile(filename, png, content_type="image/png"),
                        "action": "save_configuration",
                    },
                )
                self.assertRedirects(response, f"{reverse('core:registry_reports')}?section={section.pk}")

            self.section.refresh_from_db()
            section_b.refresh_from_db()
            self.assertTrue(self.section.teacher_signature.name.endswith("maestro-a.png"))
            self.assertTrue(section_b.teacher_signature.name.endswith("maestro-b.png"))

            response_a = self.client.get(reverse("core:registry_reports"), {"section": self.section.pk})
            response_b = self.client.get(reverse("core:registry_reports"), {"section": section_b.pk})
            self.assertContains(response_a, self.section.teacher_signature.url)
            self.assertNotContains(response_a, section_b.teacher_signature.url)
            self.assertContains(response_b, section_b.teacher_signature.url)
            self.assertNotContains(response_b, self.section.teacher_signature.url)

            from . import report_pdfs

            with patch.object(report_pdfs, "_signature_block", wraps=report_pdfs._signature_block) as signature_block:
                build_periodic_report_pdf(self.section, [self.enrollment])
                self.assertEqual(
                    signature_block.call_args.kwargs["teacher_signature"].name,
                    self.section.teacher_signature.name,
                )
                build_periodic_report_pdf(section_b, [enrollment_b])
                self.assertEqual(
                    signature_block.call_args.kwargs["teacher_signature"].name,
                    section_b.teacher_signature.name,
                )

    def test_center_seal_can_be_saved_and_rendered_centered_in_bottom_footer(self):
        from reportlab.lib.units import inch

        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        with tempfile.TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            response = self.client.post(
                reverse("core:registry_reports"),
                {
                    "report_type": "periodic",
                    "section": self.section.pk,
                    "scope": "group",
                    "school_year": self.school_year,
                    "center_seal": SimpleUploadedFile("centro-sello.png", png, content_type="image/png"),
                    "action": "save_configuration",
                },
            )
            self.assertRedirects(response, f"{reverse('core:registry_reports')}?section={self.section.pk}")

            configuration = SystemConfiguration.get_solo()
            self.assertTrue(configuration.center_seal.name.startswith("branding/seals/centro-sello"))
            response = self.client.get(response.url)
            self.assertContains(response, "Sello digital guardado actualmente")
            other_course = Course.objects.create(name="Reporte 2do")
            other_section = Section.objects.create(course=other_course, name="A", school_year=self.school_year)
            response = self.client.get(reverse("core:registry_reports"), {"section": other_section.pk})
            self.assertContains(response, configuration.center_seal.url)
            report_configuration = RegistryReportConfiguration.objects.get(
                course=self.course,
                school_year=self.school_year,
            )
            pdf = build_periodic_report_pdf(self.section, [self.enrollment], report_configuration=report_configuration)
            final_act_pdf = build_final_act_pdf(self.section, report_configuration=report_configuration)
            rcf_pdf = build_rcf_reports_pdf([self.enrollment], self.section, report_configuration=report_configuration)
            guidance_case = GuidanceCase.objects.create(
                case_number="SELLO-001",
                section=self.section,
                student=self.student,
                opened_at=date(2026, 9, 1),
                summary="Prueba de sello global",
            )
            from . import report_pdfs

            with (
                patch.object(report_pdfs, "INSTITUTION_SUBTITLE", "Centro educativo", create=True),
                patch.object(report_pdfs, "_signature_block", wraps=report_pdfs._signature_block) as signature_block_mock,
            ):
                guidance_pdf = build_guidance_case_pdf(guidance_case)
            self.assertEqual(signature_block_mock.call_args.kwargs["center_seal"].name, configuration.center_seal.name)
            signature_block = _signature_block(
                _reportlab(),
                report_configuration=report_configuration,
                available_width=7.8 * inch,
                center_seal=configuration.center_seal,
            )

        footer_table = signature_block._content[-1]
        self.assertTrue(pdf.startswith(b"%PDF"))
        self.assertTrue(final_act_pdf.startswith(b"%PDF"))
        self.assertTrue(rcf_pdf.startswith(b"%PDF"))
        self.assertTrue(guidance_pdf.startswith(b"%PDF"))
        self.assertEqual(footer_table._colWidths[1], 2 * inch)
        self.assertEqual(footer_table._colWidths[0], footer_table._colWidths[2])
        self.assertEqual(sum(footer_table._colWidths), 7.8 * inch)
        self.assertIsNotNone(footer_table._cellvalues[0][1])
        self.assertEqual(footer_table._cellStyles[0][1].alignment, "CENTER")

    def test_grades_below_seventy_are_failing(self):
        self.assertTrue(_is_failing_grade(Decimal("69.9")))
        self.assertFalse(_is_failing_grade(Decimal("70")))
        self.assertFalse(_is_failing_grade(None))

    def test_logo_save_does_not_require_student_for_individual_report(self):
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        response = self.client.post(
            reverse("core:registry_reports"),
            {
                "report_type": "rcf",
                "section": self.section.pk,
                "scope": "student",
                "student": "",
                "annual_phrase": "Configuracion independiente",
                "school_year": self.school_year,
                "report_logo": SimpleUploadedFile("independiente.png", png, content_type="image/png"),
                "action": "save_configuration",
            },
        )

        self.assertRedirects(response, f"{reverse('core:registry_reports')}?section={self.section.pk}")
        configuration = RegistryReportConfiguration.objects.get(course=self.course, school_year=self.school_year)
        self.assertTrue(configuration.logo.name.startswith("registry_reports/independiente"))

    def test_attendance_totals_and_periodic_pdf_build_with_attendance_data(self):
        Attendance.objects.create(enrollment=self.enrollment, date=date(2026, 9, 1), status=Attendance.PRESENT)
        Attendance.objects.create(enrollment=self.enrollment, date=date(2026, 9, 2), status=Attendance.ABSENT)
        Attendance.objects.create(enrollment=self.enrollment, date=date(2026, 9, 3), status=Attendance.LATE)
        Attendance.objects.create(enrollment=self.enrollment, date=date(2026, 9, 4), status=Attendance.PRESENT)

        counts = _attendance_counts([self.enrollment])
        self.assertEqual(counts, {Attendance.PRESENT: 2, Attendance.ABSENT: 1, Attendance.LATE: 1})
        pdf = build_periodic_report_pdf(self.section, [self.enrollment])
        self.assertTrue(pdf.startswith(b"%PDF"))

    def test_periodic_table_aligns_each_competency_grade_to_its_subject(self):
        language = Competency.objects.get_or_create(description="Comunicativa")[0]
        critical_thinking = Competency.objects.get_or_create(
            description="Pensamiento logico, creativo y critico / Resolucion de problemas"
        )[0]
        language_competency = SubjectCompetency.objects.create(subject=self.enrollment.section.subjects.get(), competency=language)
        math = Subject.objects.create(section=self.section, name="Matematicas")
        math_competency = SubjectCompetency.objects.create(subject=math, competency=critical_thinking)
        Grade.objects.create(
            enrollment=self.enrollment,
            subject=language_competency.subject,
            subject_competency=language_competency,
            period_1=Decimal("65"),
            recovery_1=Decimal("78"),
        )
        Grade.objects.create(
            enrollment=self.enrollment,
            subject=math,
            subject_competency=math_competency,
            period_1=Decimal("88"),
        )

        table = _periodic_table(_reportlab(), self.enrollment, self.section)
        rows = table._cellvalues

        self.assertEqual(rows[1][1].text, "Comunicativa")
        self.assertEqual(rows[1][5].text, "Pensamiento lógico, creativo y crítico / Resolución de problemas")
        self.assertEqual(rows[3][0], "Lengua Espanola")
        self.assertEqual(rows[3][1], "78")
        self.assertEqual(rows[3][5], "")
        self.assertEqual(rows[4][0], "Matematicas")
        self.assertEqual(rows[4][1], "")
        self.assertEqual(rows[4][5], "88")

    def test_periodic_report_uses_configured_director_signature(self):
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                configuration = RegistryReportConfiguration.objects.create(
                    course=self.course,
                    school_year=self.school_year,
                    director_signature=SimpleUploadedFile("director.png", png, content_type="image/png"),
                )
                from . import report_pdfs

                with patch.object(report_pdfs, "_signature_block", wraps=report_pdfs._signature_block) as signature_block:
                    pdf = build_periodic_report_pdf(self.section, [self.enrollment], report_configuration=configuration)

        self.assertTrue(pdf.startswith(b"%PDF"))
        signature_block.assert_called_once()
        self.assertIs(signature_block.call_args.args[1], configuration)

    def test_report_only_uses_subjects_enabled_for_registry(self):
        Subject.objects.create(
            section=self.section,
            name="Taller no incluido",
            include_in_registry_reports=False,
        )

        subject_names = [row["subject"].name for row in _subject_grade_matrix(self.enrollment, self.section)]

        self.assertEqual(subject_names, ["Lengua Espanola"])

    def test_all_reports_share_curricular_order_and_include_all_subjects(self):
        names = [
            "Zoologia",
            "Artes Visuales",
            "Matematicas",
            "Ciencias Naturales",
            "Historia",
            "Ingles",
            "Musica",
            "Educacion Fisica",
            "Formacion Integral",
            "Tecnologia",
            "Frances",
            "Ciencias Sociales",
            "Educacion Artistica",
            "F.I.H.R",
            "Salida de Idiomas",
            "Salida de Espanol",
        ]
        for name in names:
            Subject.objects.create(section=self.section, name=name)

        Subject.objects.create(
            section=self.section,
            name="Salida de prueba",
            include_in_registry_reports=False,
        )

        prioritized_names = [
            "Lengua Espanola",
            "Ingles",
            "Frances",
            "Matematicas",
            "Ciencias Sociales",
            "Ciencias Naturales",
            "Educacion Fisica",
            "Educacion Artistica",
            "F.I.H.R",
        ]
        remaining_names = sorted(
            name
            for name in ["Zoologia", "Artes Visuales", "Historia", "Musica", "Formacion Integral", "Tecnologia"]
        )
        optional_names = ["Salida de Espanol", "Salida de Idiomas"]
        expected_names = prioritized_names + remaining_names + optional_names
        report_subject_names = [subject.name for subject in _report_subjects(self.section)]
        matrix_subject_names = [
            row["subject"].name for row in _subject_grade_matrix(self.enrollment, self.section)
        ]

        self.assertEqual(report_subject_names, expected_names)
        self.assertEqual(matrix_subject_names, expected_names)

        from . import report_pdfs

        reportlab = _reportlab()
        original_table = reportlab["Table"]
        captured_tables = []

        def capture_table(data, *args, **kwargs):
            if data and data[0][:3] == ["NO", "APELLIDOS", "NOMBRE(S)"]:
                captured_tables.append(data)
            return original_table(data, *args, **kwargs)

        with patch.object(
            report_pdfs,
            "_reportlab",
            return_value={**reportlab, "Table": capture_table},
        ):
            pdf = build_final_act_pdf(self.section)

        self.assertTrue(pdf.startswith(b"%PDF"))
        subject_headers = [cell.text for cell in captured_tables[0][0][3:-3:4]]
        self.assertEqual(subject_headers, expected_names)

    def test_grade_statistics_use_the_report_subject_order(self):
        names = [
            "Salida de Español",
            "Matemáticas",
            "Ciencias Sociales",
            "Inglés",
            "Lengua Española",
        ]
        teacher = Teacher.objects.create(first_name="Docente", last_name="Estadisticas")
        for name in names:
            subject = Subject.objects.create(section=self.section, name=name)
            TeachingAssignment.objects.create(section=self.section, subject=subject, teacher=teacher)
            Grade.objects.create(enrollment=self.enrollment, subject=subject, period_1=Decimal("80"))

        response = self.client.get(reverse("core:grade_stats"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [row["subject__name"] for row in response.context["by_subject"]],
            ["Lengua Española", "Inglés", "Matemáticas", "Ciencias Sociales", "Salida de Español"],
        )


class SchoolYearSelectionTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("year-admin", "year-admin@example.com", "password")
        self.client.force_login(self.admin)
        configuration = SystemConfiguration.get_solo()
        configuration.current_school_year = "2026-2027"
        configuration.save(update_fields=["current_school_year"])
        self.course = Course.objects.create(name="Curso selector de periodo")
        self.teacher = Teacher.objects.create(first_name="Docente", last_name="Periodo")
        self.old_section = Section.objects.create(
            course=self.course,
            name="A",
            school_year="2025-2026",
            responsible=self.teacher,
        )
        self.current_section = Section.objects.create(
            course=self.course,
            name="B",
            school_year="2026-2027",
            responsible=self.teacher,
        )
        Subject.objects.create(section=self.old_section, name="Materia anterior")
        Subject.objects.create(section=self.current_section, name="Materia actual")

    def test_admin_school_year_selection_persists_between_queries(self):
        response = self.client.get(
            reverse("core:subject_list"),
            {"school_year": "2025-2026", "q": "Materia anterior"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Materia anterior")
        self.assertNotContains(response, "Materia actual")

        response = self.client.get(reverse("core:teaching_assignment_list"))
        self.assertEqual(response.context["selected_school_year"], "2025-2026")
        self.assertEqual(self.client.session["selected_school_year"], "2025-2026")

    def test_subject_create_uses_selected_school_year(self):
        self.client.get(reverse("core:subject_list"), {"school_year": "2025-2026"})

        response = self.client.get(reverse("core:subject_create"))

        self.assertEqual(response.status_code, 200)
        section_ids = set(response.context["form"].fields["section"].queryset.values_list("pk", flat=True))
        self.assertIn(self.old_section.pk, section_ids)
        self.assertNotIn(self.current_section.pk, section_ids)
        self.assertContains(response, "Ano escolar de trabajo: <strong>2025-2026</strong>", html=True)


class TeachingAssignmentDeleteTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("assignment-admin", "assignment@example.com", "password")
        self.client.force_login(self.admin)
        self.course = Course.objects.create(name="Curso para eliminar docencia")
        self.section = Section.objects.create(course=self.course, name="A", school_year="2026-2027")
        self.subject = Subject.objects.create(section=self.section, name="Matematica")
        self.teacher = Teacher.objects.create(first_name="Docente", last_name="Prueba")
        self.assignment = TeachingAssignment.objects.create(
            section=self.section,
            subject=self.subject,
            teacher=self.teacher,
        )

    def test_assignment_lists_show_delete_action(self):
        delete_url = reverse("core:teaching_assignment_delete", args=[self.assignment.pk])

        response = self.client.get(reverse("core:teaching_assignment_list"), {"school_year": "2026-2027"})
        self.assertContains(response, delete_url)

        response = self.client.get(reverse("core:section_assignments", args=[self.section.pk]))
        self.assertContains(response, delete_url)

    def test_delete_requires_confirmation_and_removes_only_assignment(self):
        delete_url = reverse("core:teaching_assignment_delete", args=[self.assignment.pk])

        response = self.client.get(delete_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Confirmar eliminacion")
        self.assertTrue(TeachingAssignment.objects.filter(pk=self.assignment.pk).exists())

        response = self.client.post(delete_url)
        self.assertRedirects(response, reverse("core:teaching_assignment_list"))
        self.assertFalse(TeachingAssignment.objects.filter(pk=self.assignment.pk).exists())
        self.assertTrue(Subject.objects.filter(pk=self.subject.pk).exists())
        self.assertTrue(Teacher.objects.filter(pk=self.teacher.pk).exists())

    def test_assignment_list_can_be_filtered_by_teacher(self):
        other_teacher = Teacher.objects.create(first_name="Otro", last_name="Docente")
        other_subject = Subject.objects.create(section=self.section, name="Lengua Espanola")
        TeachingAssignment.objects.create(
            section=self.section,
            subject=other_subject,
            teacher=other_teacher,
        )

        response = self.client.get(
            reverse("core:teaching_assignment_list"),
            {"school_year": "2026-2027", "teacher": self.teacher.pk},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_teacher_id"], self.teacher.pk)
        self.assertContains(response, 'name="teacher"')
        self.assertContains(response, str(self.teacher))
        self.assertEqual(list(response.context["object_list"]), [self.assignment])
        self.assertIn(other_teacher, response.context["teacher_filter_options"])


class AdministrativeEmployeeCatalogTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser("catalog-admin", "admin@example.com", "password")
        cls.nationality = Nationality.objects.create(name="Nacionalidad de prueba")
        cls.other_nationality = Nationality.objects.create(name="Otra nacionalidad de prueba")
        cls.province = Province.objects.create(name="Provincia de prueba", nationality=cls.nationality)
        cls.other_province = Province.objects.create(name="Otra provincia de prueba", nationality=cls.other_nationality)
        cls.city = City.objects.create(province=cls.province, name="Ciudad de prueba")
        cls.other_city = City.objects.create(province=cls.other_province, name="Otra ciudad")
        cls.employee_type = EmployeeType.objects.create(name="Tipo de prueba")
        cls.other_employee_type = EmployeeType.objects.create(name="Otro tipo de prueba")
        cls.position = EmployeePosition.objects.create(
            employee_type=cls.employee_type,
            name="Posición de prueba",
        )
        cls.other_position = EmployeePosition.objects.create(
            employee_type=cls.other_employee_type,
            name="Otra posición",
        )

    def setUp(self):
        self.client.force_login(self.admin)

    def test_city_endpoint_filters_by_province(self):
        response = self.client.get(
            reverse("core:birth_cities_options"),
            {"province": self.province.pk},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["cities"], [{"id": self.city.pk, "text": self.city.name}])

    def test_province_endpoint_filters_by_nationality(self):
        response = self.client.get(
            reverse("core:birth_provinces_options"),
            {"nationality": self.nationality.pk},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["provinces"], [{"id": self.province.pk, "text": self.province.name}])

    def test_position_endpoint_filters_by_employee_type(self):
        response = self.client.get(
            reverse("core:employee_positions_options"),
            {"employee_type": self.employee_type.pk},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["positions"],
            [{"id": self.position.pk, "text": self.position.name}],
        )

    def test_form_limits_dependent_catalogs(self):
        form = AdministrativeEmployeeForm(
            data={
                "nationality": self.nationality.pk,
                "birth_province": self.province.pk,
                "employee_type": self.employee_type.pk,
            }
        )

        self.assertQuerySetEqual(form.fields["birth_province"].queryset, [self.province])
        self.assertQuerySetEqual(form.fields["birthplace"].queryset, [self.city])
        self.assertQuerySetEqual(form.fields["position"].queryset, [self.position])

    def test_gender_is_a_select_with_expected_options(self):
        form = AdministrativeEmployeeForm()

        self.assertEqual(
            list(form.fields["gender"].choices),
            [("", "---------"), ("Masculino", "Masculino"), ("Femenino", "Femenino")],
        )
        self.assertEqual(form.fields["active"].label, "Personal administrativo habilitado")

    def test_inactive_employee_is_visible_only_to_administrator(self):
        inactive_employee = AdministrativeEmployee.objects.create(
            first_name="Empleado",
            last_name="Inactivo",
            active=False,
        )
        regular_user = User.objects.create_user("people-viewer", password="password")
        regular_user.user_permissions.add(
            Permission.objects.get(codename="manage_people", content_type__app_label="core")
        )

        self.client.force_login(self.admin)
        admin_response = self.client.get(reverse("core:employee_list"))
        self.assertContains(admin_response, "Inactivo, Empleado")

        self.client.force_login(regular_user)
        regular_response = self.client.get(reverse("core:employee_list"))
        self.assertNotContains(regular_response, str(inactive_employee))

    def test_employee_active_field_can_disable_employee(self):
        response = self.client.post(
            reverse("core:employee_create"),
            {
                "first_name": "Empleado",
                "last_name": "Deshabilitado",
                "active": "",
            },
        )

        self.assertEqual(response.status_code, 302)
        employee = AdministrativeEmployee.objects.get(first_name="Empleado")
        self.assertFalse(employee.active)

    def test_employee_list_assigns_order_numbers(self):
        first = AdministrativeEmployee.objects.create(first_name="Ana", last_name="Alba")
        second = AdministrativeEmployee.objects.create(first_name="Bea", last_name="Bravo")

        response = self.client.get(reverse("core:employee_list"))

        self.assertEqual(
            [(employee, employee.order_number) for employee in response.context["object_list"]],
            [(first, 1), (second, 2)],
        )

    def test_employee_phone_is_saved_and_can_be_updated(self):
        response = self.client.post(reverse("core:employee_create"), {
            "first_name": "Ana", "last_name": "Perez", "phone": "809-555-0101",
        })
        self.assertEqual(response.status_code, 302)
        employee = AdministrativeEmployee.objects.get(first_name="Ana")
        self.assertEqual(employee.phones.get().number, "809-555-0101")
        response = self.client.post(reverse("core:employee_update", args=[employee.pk]), {
            "first_name": "Ana", "last_name": "Perez", "phone": "809-555-0102",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(employee.phones.get().number, "809-555-0102")

    def test_employee_birth_date_is_shown_and_saved_on_edit(self):
        employee = AdministrativeEmployee.objects.create(
            first_name="Ana", last_name="Perez", birth_date=date(1985, 4, 12)
        )
        url = reverse("core:employee_update", args=[employee.pk])
        response = self.client.get(url)
        self.assertContains(response, 'type="date"')
        self.assertContains(response, 'value="1985-04-12"')

        response = self.client.post(url, {
            "first_name": "Ana", "last_name": "Perez", "birth_date": "1986-05-13",
        })
        self.assertRedirects(response, reverse("core:employee_list"))
        employee.refresh_from_db()
        self.assertEqual(employee.birth_date, date(1986, 5, 13))


    def test_form_rejects_city_or_position_from_another_parent(self):
        form = AdministrativeEmployeeForm(
            data={
                "first_name": "Ana",
                "last_name": "Pérez",
                "nationality": self.nationality.pk,
                "birth_province": self.province.pk,
                "birthplace": self.other_city.pk,
                "employee_type": self.employee_type.pk,
                "position": self.other_position.pk,
            }
        )

        self.assertFalse(form.is_valid())
        self.assertIn("birthplace", form.errors)
        self.assertIn("position", form.errors)

    def test_form_rejects_province_from_another_nationality(self):
        form = AdministrativeEmployeeForm(data={
            "first_name": "Ana", "last_name": "Perez",
            "nationality": self.nationality.pk,
            "birth_province": self.other_province.pk,
        })
        self.assertFalse(form.is_valid())
        self.assertIn("birth_province", form.errors)


class SectionEnrollmentTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser("enrollment-admin", "admin@example.com", "password"))
        self.course = Course.objects.create(name="Curso pruebas inscripcion")
        self.section = Section.objects.create(course=self.course, name="A", school_year="2026-2027")
        configuration = SystemConfiguration.get_solo()
        configuration.current_school_year = "2026-2027"
        configuration.save(update_fields=["current_school_year"])
        self.student = Student.objects.create(first_name="Eva", last_name="Perez", new_admission=True)

    def test_enrollment_is_assigned_to_selected_section(self):
        response = self.client.post(reverse("core:section_enrollment", args=[self.section.pk]), {
            "students": [self.student.pk],
        })
        self.assertRedirects(response, reverse("core:section_students", args=[self.section.pk]))
        enrollment = Enrollment.objects.get(student=self.student)
        self.assertEqual(enrollment.section, self.section)
        self.student.refresh_from_db()
        self.assertFalse(self.student.new_admission)

    def test_section_delete_identifies_protected_relationship(self):
        Subject.objects.create(section=self.section, name="Asignatura protegida")

        response = self.client.post(
            reverse("core:section_delete", args=[self.section.pk]),
            follow=True,
        )

        self.assertRedirects(response, reverse("core:section_list"))
        self.assertTrue(Section.objects.filter(pk=self.section.pk).exists())
        self.assertContains(response, "asignatura")

    def test_section_list_can_filter_by_assigned_teacher(self):
        other_section = Section.objects.create(
            course=self.course,
            name="B",
            school_year="2026-2027",
        )
        teacher = Teacher.objects.create(first_name="Ana", last_name="Docente")
        other_teacher = Teacher.objects.create(first_name="Bruno", last_name="Docente")
        subject = Subject.objects.create(section=self.section, name="Matemáticas", weekly_hours=5)
        other_subject = Subject.objects.create(section=other_section, name="Lengua", weekly_hours=4)
        TeachingAssignment.objects.create(section=self.section, subject=subject, teacher=teacher)
        TeachingAssignment.objects.create(section=other_section, subject=other_subject, teacher=other_teacher)

        response = self.client.get(reverse("core:section_list"), {"teacher": teacher.pk})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="teacher-filter"')
        self.assertContains(response, "Ana Docente")
        self.assertContains(response, f'<option value="{teacher.pk}" selected>')
        self.assertEqual([item.pk for item in response.context["object_list"]], [self.section.pk])


class StudentSectionOrderTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser("order-admin", "admin@example.com", "password"))
        configuration = SystemConfiguration.get_solo()
        configuration.current_school_year = "2026-2027"
        configuration.save(update_fields=["current_school_year"])
        course = Course.objects.create(name="Curso orden pruebas")
        self.section_a = Section.objects.create(course=course, name="A", school_year="2026-2027")
        self.section_b = Section.objects.create(course=course, name="B", school_year="2026-2027")
        self.zeta = Student.objects.create(first_name="Zoe", last_name="Zapata Cruz")
        self.alba = Student.objects.create(first_name="Ana", last_name="Alba Diaz")
        self.brito = Student.objects.create(first_name="Bea", last_name="Brito Santos")
        for student, section in ((self.zeta, self.section_a), (self.alba, self.section_a), (self.brito, self.section_b)):
            Enrollment.objects.create(student=student, course=course, section=section, school_year="2026-2027")

    def test_section_numbers_follow_first_surname_and_restart_per_section(self):
        response = self.client.get(reverse("core:section_students", args=[self.section_a.pk]))
        self.assertEqual([(item.student, item.order_number) for item in response.context["object_list"]], [
            (self.alba, 1), (self.zeta, 2),
        ])
        response = self.client.get(reverse("core:section_students", args=[self.section_b.pk]))
        self.assertEqual(response.context["object_list"][0].order_number, 1)

    def test_search_keeps_section_number_in_student_index(self):
        response = self.client.get(reverse("core:student_list"), {"q": "Zapata"})
        self.assertEqual(response.context["object_list"][0].order_number, 2)
        self.assertEqual(response.context["object_list"][0].current_section, self.section_a)

    def test_new_student_is_inserted_alphabetically_and_list_numbers_are_recalculated(self):
        new_student = Student.objects.create(first_name="Bea", last_name="Álvarez")
        Enrollment.objects.create(
            student=new_student,
            course=self.section_a.course,
            section=self.section_a,
            school_year="2026-2027",
        )

        response = self.client.get(reverse("core:section_students", args=[self.section_a.pk]))
        self.assertEqual(
            [(item.student, item.order_number) for item in response.context["object_list"]],
            [(self.alba, 1), (new_student, 2), (self.zeta, 3)],
        )

        attendance_response = self.client.get(reverse("core:section_attendance", args=[self.section_a.pk]))
        self.assertEqual(
            [
                (row["enrollment"].student, row["order_number"])
                for row in attendance_response.context["rows"]
            ],
            [(self.alba, 1), (new_student, 2), (self.zeta, 3)],
        )

        teacher = Teacher.objects.create(first_name="Pablo", last_name="Martinez")
        subject = Subject.objects.create(section=self.section_a, name="Matematicas")
        assignment = TeachingAssignment.objects.create(
            section=self.section_a,
            subject=subject,
            teacher=teacher,
        )
        gradebook_response = self.client.get(reverse("core:gradebook", args=[assignment.pk]))
        self.assertEqual(
            [
                (row["enrollment"].student, row["order_number"])
                for row in gradebook_response.context["rows"]
            ],
            [(self.alba, 1), (new_student, 2), (self.zeta, 3)],
        )

    def test_manual_reordering_is_saved_and_used_across_student_lists(self):
        alba_enrollment = Enrollment.objects.get(student=self.alba)
        zeta_enrollment = Enrollment.objects.get(student=self.zeta)
        order_url = reverse("core:section_student_order", args=[self.section_a.pk])

        response = self.client.post(
            order_url,
            {"enrollment_ids": [zeta_enrollment.pk, alba_enrollment.pk]},
        )

        self.assertRedirects(response, reverse("core:section_students", args=[self.section_a.pk]))
        zeta_enrollment.refresh_from_db()
        alba_enrollment.refresh_from_db()
        self.assertEqual(zeta_enrollment.list_order, 1)
        self.assertEqual(alba_enrollment.list_order, 2)

        section_response = self.client.get(reverse("core:section_students", args=[self.section_a.pk]))
        self.assertEqual(
            [
                (enrollment.student, enrollment.order_number)
                for enrollment in section_response.context["object_list"]
            ],
            [(self.zeta, 1), (self.alba, 2)],
        )

        course_response = self.client.get(reverse("core:course_students", args=[self.section_a.course_id]))
        self.assertEqual(
            [
                (enrollment.section, enrollment.student, enrollment.order_number)
                for enrollment in course_response.context["object_list"]
            ],
            [(self.section_a, self.zeta, 1), (self.section_a, self.alba, 2), (self.section_b, self.brito, 1)],
        )

        attendance_response = self.client.get(reverse("core:section_attendance", args=[self.section_a.pk]))
        self.assertEqual(
            [
                (row["enrollment"].student, row["order_number"])
                for row in attendance_response.context["rows"]
            ],
            [(self.zeta, 1), (self.alba, 2)],
        )

        teacher = Teacher.objects.create(first_name="Pablo", last_name="Martinez")
        subject = Subject.objects.create(section=self.section_a, name="Matematicas")
        assignment = TeachingAssignment.objects.create(
            section=self.section_a,
            subject=subject,
            teacher=teacher,
        )
        gradebook_response = self.client.get(reverse("core:gradebook", args=[assignment.pk]))
        self.assertEqual(
            [
                (row["enrollment"].student, row["order_number"])
                for row in gradebook_response.context["rows"]
            ],
            [(self.zeta, 1), (self.alba, 2)],
        )

    def test_manual_reordering_rejects_incomplete_student_lists(self):
        alba_enrollment = Enrollment.objects.get(student=self.alba)

        response = self.client.post(
            reverse("core:section_student_order", args=[self.section_a.pk]),
            {"enrollment_ids": [alba_enrollment.pk]},
            follow=True,
        )

        self.assertRedirects(response, reverse("core:section_student_order", args=[self.section_a.pk]))
        alba_enrollment.refresh_from_db()
        self.assertIsNone(alba_enrollment.list_order)
        self.assertContains(response, "La lista cambio mientras la editabas")

    def test_course_index_groups_section_numbers(self):
        response = self.client.get(reverse("core:course_students", args=[self.section_a.course_id]))
        self.assertEqual(
            [(item.section.name, item.order_number) for item in response.context["object_list"]],
            [("A", 1), ("A", 2), ("B", 1)],
        )

    def test_attendance_only_lists_selected_section_with_order_numbers(self):
        response = self.client.get(reverse("core:section_attendance", args=[self.section_a.pk]))

        self.assertEqual(
            [(row["enrollment"].student, row["order_number"]) for row in response.context["rows"]],
            [(self.alba, 1), (self.zeta, 2)],
        )
        self.assertNotContains(response, self.brito.first_name)
        self.assertContains(response, "No. 1")

    def test_attendance_post_does_not_create_records_for_another_section(self):
        enrollment_a = Enrollment.objects.get(student=self.alba)
        enrollment_b = Enrollment.objects.get(student=self.brito)

        self.client.post(
            reverse("core:section_attendance", args=[self.section_a.pk]),
            {
                "date": "2026-10-01",
                f"status_{enrollment_a.pk}": Attendance.ABSENT,
                f"status_{enrollment_b.pk}": Attendance.LATE,
            },
        )

        self.assertTrue(Attendance.objects.filter(enrollment=enrollment_a, date="2026-10-01").exists())
        self.assertFalse(Attendance.objects.filter(enrollment=enrollment_b, date="2026-10-01").exists())

    def test_gradebook_only_lists_students_from_assignment_section(self):
        teacher = Teacher.objects.create(first_name="Pablo", last_name="Martinez")
        subject = Subject.objects.create(section=self.section_a, name="Matematicas")
        assignment = TeachingAssignment.objects.create(
            section=self.section_a,
            subject=subject,
            teacher=teacher,
        )

        response = self.client.get(reverse("core:gradebook", args=[assignment.pk]))

        self.assertEqual(
            [row["enrollment"].student for row in response.context["rows"]],
            [self.alba, self.zeta],
        )
        self.assertNotContains(response, self.brito.first_name)


class GradeRecoveryTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("recovery-admin", "recovery@example.com", "password")
        self.client.force_login(self.admin)
        configuration = SystemConfiguration.get_solo()
        configuration.current_school_year = "2026-2027"
        configuration.save(update_fields=["current_school_year"])
        self.course = Course.objects.create(name="Curso recuperacion")
        self.section = Section.objects.create(course=self.course, name="A", school_year="2026-2027")
        self.student = Student.objects.create(first_name="Ana", last_name="Alba")
        self.enrollment = Enrollment.objects.create(
            student=self.student,
            course=self.course,
            section=self.section,
            school_year="2026-2027",
        )
        self.teacher = Teacher.objects.create(first_name="Docente", last_name="Prueba")
        self.subject = Subject.objects.create(section=self.section, name="Matematicas")
        self.assignment = TeachingAssignment.objects.create(
            section=self.section,
            subject=self.subject,
            teacher=self.teacher,
        )

    def test_each_recovery_replaces_its_failed_period(self):
        grade = Grade.objects.create(
            enrollment=self.enrollment,
            subject=self.subject,
            period_1=50,
            period_2=80,
            recovery_1=75,
            period_3=65,
            period_4=60,
            recovery_3=72,
            recovery_4=71,
        )

        self.assertEqual(grade.effective_periods, [Decimal("75"), Decimal("80"), Decimal("72"), Decimal("71")])
        self.assertEqual(grade.average, Decimal("74.5"))

    def test_recovery_is_not_applied_when_period_is_at_least_70(self):
        grade = Grade.objects.create(
            enrollment=self.enrollment,
            subject=self.subject,
            period_1=70,
            period_2=80,
            recovery_1=95,
        )

        self.assertEqual(grade.effective_periods[:2], [Decimal("70"), Decimal("80")])

    def test_template_contains_recovery_columns_and_imports_them(self):
        response = self.client.get(reverse("core:grade_template", args=[self.assignment.pk]))
        workbook = load_workbook(BytesIO(response.content))
        sheet = workbook["Calificaciones"]
        headers = {cell.value: cell.column for cell in sheet[11] if cell.value}

        self.assertFalse(sheet.protection.sheet)
        self.assertIn("c1_rp1", headers)
        self.assertIn("c1_rp4", headers)
        self.assertIn("<70", sheet.cell(row=12, column=37).value)

        sheet.cell(row=12, column=headers["c1_p1"]).value = 50
        sheet.cell(row=12, column=headers["c1_p2"]).value = 80
        sheet.cell(row=12, column=headers["c1_rp1"]).value = 75
        output = BytesIO()
        workbook.save(output)
        upload = SimpleUploadedFile(
            "calificaciones.xlsx",
            output.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

        preview_response = self.client.post(
            reverse("core:grade_import"),
            {
                "teaching_assignment": self.assignment.pk,
                "excel_file": upload,
                "action": "preview",
            },
        )
        self.assertEqual(preview_response.status_code, 200)
        self.client.post(
            reverse("core:grade_import"),
            {"teaching_assignment": self.assignment.pk, "action": "confirm"},
        )

        grade = Grade.objects.get(
            enrollment=self.enrollment,
            subject=self.subject,
            subject_competency__isnull=False,
            recovery_1=75,
        )
        self.assertEqual(grade.recovery_1, Decimal("75"))

    def test_import_keeps_failed_grade_when_recovery_is_empty(self):
        response = self.client.get(reverse("core:grade_template", args=[self.assignment.pk]))
        workbook = load_workbook(BytesIO(response.content))
        sheet = workbook["Calificaciones"]
        headers = {cell.value: cell.column for cell in sheet[11] if cell.value}
        sheet.cell(row=12, column=headers["c1_p1"]).value = 55
        sheet.cell(row=12, column=headers["c1_rp1"]).value = None
        output = BytesIO()
        workbook.save(output)
        upload = SimpleUploadedFile(
            "calificaciones-menores-70.xlsx",
            output.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

        preview_response = self.client.post(
            reverse("core:grade_import"),
            {
                "teaching_assignment": self.assignment.pk,
                "excel_file": upload,
                "action": "preview",
            },
        )

        self.assertEqual(preview_response.context["preview"]["valid"], 1)
        self.assertEqual(preview_response.context["preview"]["skipped"], 0)
        self.client.post(
            reverse("core:grade_import"),
            {"teaching_assignment": self.assignment.pk, "action": "confirm"},
        )
        grade = Grade.objects.get(
            enrollment=self.enrollment,
            subject=self.subject,
            subject_competency__isnull=False,
            period_1=55,
        )
        self.assertIsNone(grade.recovery_1)
        self.assertEqual(grade.effective_periods[0], Decimal("55"))

    def test_import_reports_invalid_workbook_instead_of_server_error(self):
        upload = SimpleUploadedFile(
            "calificaciones.xlsx",
            b"not an xlsx workbook",
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

        response = self.client.post(
            reverse("core:grade_import"),
            {
                "teaching_assignment": self.assignment.pk,
                "excel_file": upload,
                "action": "preview",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].has_error("excel_file"))


class TeacherListOrderTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser("teacher-order-admin", "teacher-admin@example.com", "password"))

    def test_teacher_list_numbers_follow_name_order(self):
        alpha = Teacher.objects.create(first_name="Ordenado", last_name="Alfa")
        bravo = Teacher.objects.create(first_name="Ordenado", last_name="Bravo")
        charlie = Teacher.objects.create(first_name="Ordenado", last_name="Charlie")

        response = self.client.get(reverse("core:teacher_list"), {"q": "Ordenado"})

        self.assertEqual(
            [(teacher, teacher.order_number) for teacher in response.context["object_list"]],
            [(alpha, 1), (bravo, 2), (charlie, 3)],
        )


class UserCrudTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("user-admin", "user-admin@example.com", "password")
        self.client.force_login(self.admin)

    def test_user_list_assigns_order_numbers(self):
        User.objects.create_user("alpha-user", password="password123")
        User.objects.create_user("bravo-user", password="password123")

        response = self.client.get(reverse("core:user_access_list"), {"q": "-user"})

        self.assertEqual(
            [(user.username, user.order_number) for user in response.context["object_list"]],
            [("alpha-user", 1), ("bravo-user", 2)],
        )

    def test_user_list_shows_linked_administrative_employee(self):
        user = User.objects.create_user("linked-employee")
        AdministrativeEmployee.objects.create(
            first_name="Ana",
            last_name="Secretaria",
            user=user,
        )

        response = self.client.get(reverse("core:user_access_list"))

        self.assertContains(response, "Administrativo: Ana Secretaria")

    def test_user_can_be_created_with_password(self):
        response = self.client.post(reverse("core:user_create"), {
            "username": "created-user",
            "first_name": "Usuario",
            "last_name": "Creado",
            "email": "created@example.com",
            "password1": "strong-pass-123",
            "password2": "strong-pass-123",
        })

        self.assertRedirects(response, reverse("core:user_access_list"))
        created_user = User.objects.get(username="created-user")
        self.assertTrue(created_user.check_password("strong-pass-123"))

    def test_user_can_be_linked_to_administrative_employee(self):
        employee = AdministrativeEmployee.objects.create(
            first_name="Ana",
            last_name="Secretaria",
        )

        response = self.client.post(reverse("core:user_create"), {
            "username": "secretaria",
            "first_name": "Ana",
            "last_name": "Secretaria",
            "password1": "strong-pass-123",
            "password2": "strong-pass-123",
            "administrative_employee": employee.pk,
        })

        self.assertRedirects(response, reverse("core:user_access_list"))
        user = User.objects.get(username="secretaria")
        employee.refresh_from_db()
        self.assertEqual(employee.user, user)

    def test_user_can_be_linked_to_teacher_and_administrative_employee(self):
        teacher = Teacher.objects.create(first_name="Maria", last_name="Docente")
        employee = AdministrativeEmployee.objects.create(
            first_name="Maria",
            last_name="Administrativa",
        )

        response = self.client.post(reverse("core:user_create"), {
            "username": "dual-role",
            "first_name": "Maria",
            "last_name": "Personal",
            "password1": "strong-pass-123",
            "password2": "strong-pass-123",
            "teacher": teacher.pk,
            "administrative_employee": employee.pk,
        })

        self.assertRedirects(response, reverse("core:user_access_list"))
        user = User.objects.get(username="dual-role")
        teacher.refresh_from_db()
        employee.refresh_from_db()
        self.assertEqual(teacher.user, user)
        self.assertEqual(employee.user, user)

    def test_user_can_be_deleted_but_not_self(self):
        user = User.objects.create_user("deletable-user", password="password123")

        response = self.client.post(reverse("core:user_delete", args=[user.pk]))

        self.assertRedirects(response, reverse("core:user_access_list"))
        self.assertFalse(User.objects.filter(pk=user.pk).exists())
        self.assertEqual(self.client.post(reverse("core:user_delete", args=[self.admin.pk])).status_code, 404)


class InactivePeopleVisibilityTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("people-admin", "people-admin@example.com", "password")
        self.viewer = User.objects.create_user("people-viewer", password="password")
        permission = Permission.objects.get(codename="view_all_people")
        self.viewer.user_permissions.add(permission)
        self.active_teacher = Teacher.objects.create(first_name="Activo", last_name="Docente", active=True)
        self.inactive_teacher = Teacher.objects.create(first_name="Inactivo", last_name="Docente", active=False)
        self.active_student = Student.objects.create(first_name="Activo", last_name="Estudiante", active=True)
        self.inactive_student = Student.objects.create(first_name="Inactivo", last_name="Estudiante", active=False)

    def test_non_admin_users_do_not_see_inactive_people(self):
        self.client.force_login(self.viewer)
        teacher_response = self.client.get(reverse("core:teacher_list"))
        student_response = self.client.get(reverse("core:student_list"))

        self.assertIn(self.active_teacher, teacher_response.context["object_list"])
        self.assertNotIn(self.inactive_teacher, teacher_response.context["object_list"])
        self.assertIn(self.active_student, student_response.context["object_list"])
        self.assertNotIn(self.inactive_student, student_response.context["object_list"])

    def test_administrators_can_see_inactive_people(self):
        self.client.force_login(self.admin)

        self.assertIn(self.inactive_teacher, self.client.get(reverse("core:teacher_list")).context["object_list"])
        self.assertIn(self.inactive_student, self.client.get(reverse("core:student_list")).context["object_list"])


class StudentTransferTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("transfer-admin", "admin@example.com", "password")
        self.client.force_login(self.admin)
        self.school_year = "2026-2027"
        configuration = SystemConfiguration.get_solo()
        configuration.current_school_year = self.school_year
        configuration.save(update_fields=["current_school_year"])

        self.course_1 = Course.objects.create(name="1ro")
        self.section_1a = Section.objects.create(course=self.course_1, name="A", school_year=self.school_year)
        self.section_1b = Section.objects.create(course=self.course_1, name="B", school_year=self.school_year)

        self.course_2 = Course.objects.create(name="2do")
        self.section_2a = Section.objects.create(course=self.course_2, name="A", school_year=self.school_year)

        self.student = Student.objects.create(first_name="Carlos", last_name="Santana")
        self.enrollment = Enrollment.objects.create(
            student=self.student,
            course=self.course_1,
            section=self.section_1a,
            school_year=self.school_year,
            active=True,
        )

    def test_form_binds_and_validates_section_correctly(self):
        form = StudentTransferForm(
            data={"course": self.course_1.pk, "section": self.section_1b.pk},
            school_year=self.school_year,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["course"], self.course_1)
        self.assertEqual(form.cleaned_data["section"], self.section_1b)

    def test_transfer_between_sections_in_same_course(self):
        subject_a = Subject.objects.create(section=self.section_1a, name="Matematicas")
        subject_b = Subject.objects.create(section=self.section_1b, name="Matematicas")
        grade = Grade.objects.create(enrollment=self.enrollment, subject=subject_a, period_1=90)

        url = reverse("core:student_transfer", args=[self.student.pk])
        next_url = reverse("core:section_students", args=[self.section_1a.pk])
        response = self.client.post(f"{url}?next={next_url}", {
            "course": self.course_1.pk,
            "section": self.section_1b.pk,
            "next": next_url,
        })
        self.assertRedirects(response, next_url)

        self.enrollment.refresh_from_db()
        self.assertTrue(self.enrollment.active)
        self.assertEqual(self.enrollment.section, self.section_1b)
        self.assertEqual(self.enrollment.course, self.course_1)

        grade.refresh_from_db()
        self.assertEqual(grade.subject, subject_b)

    def test_transfer_to_different_course(self):
        url = reverse("core:student_transfer", args=[self.student.pk])
        response = self.client.post(url, {
            "course": self.course_2.pk,
            "section": self.section_2a.pk,
        })
        self.assertRedirects(response, reverse("core:student_list"))

        self.enrollment.refresh_from_db()
        self.assertFalse(self.enrollment.active)

        new_enrollment = Enrollment.objects.get(
            student=self.student,
            course=self.course_2,
            school_year=self.school_year,
        )
        self.assertTrue(new_enrollment.active)
        self.assertEqual(new_enrollment.section, self.section_2a)

    def test_student_without_active_enrollment_can_choose_course_and_section(self):
        student = Student.objects.create(first_name="Nuevo", last_name="Ingreso")
        url = reverse("core:student_transfer", args=[student.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Sin inscripcion activa")

        response = self.client.post(url, {
            "course": self.course_2.pk,
            "section": self.section_2a.pk,
            "school_year": self.school_year,
        })
        self.assertRedirects(response, reverse("core:student_list"))
        enrollment = Enrollment.objects.get(student=student, school_year=self.school_year)
        self.assertTrue(enrollment.active)
        self.assertEqual(enrollment.section, self.section_2a)

    def test_transfer_same_section_shows_warning(self):
        url = reverse("core:student_transfer", args=[self.student.pk])
        response = self.client.post(url, {
            "course": self.course_1.pk,
            "section": self.section_1a.pk,
        })
        self.assertRedirects(response, reverse("core:student_list"))
        self.enrollment.refresh_from_db()
        self.assertTrue(self.enrollment.active)
        self.assertEqual(self.enrollment.section, self.section_1a)
