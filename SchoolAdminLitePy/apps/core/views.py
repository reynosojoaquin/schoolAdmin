from datetime import date
from decimal import Decimal, InvalidOperation
from collections import Counter
import logging
import unicodedata
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from django import forms
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.contrib.auth.models import Group, User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Avg, Case, Count, DecimalField, ExpressionWrapper, F, Sum, When
from django.db.models.deletion import ProtectedError
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils import timezone
from django.views import View
from django.views.decorators.http import require_http_methods
from django.views.generic import CreateView, DeleteView, DetailView, ListView, TemplateView, UpdateView
from kombu.exceptions import OperationalError
from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Border, Font, PatternFill, Protection, Side
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException

from .forms import (
    AdministrativeEmployeeForm,
    BankAccountForm,
    BankReconciliationForm,
    CafeCategoryForm,
    CafeMovementForm,
    CafeProductForm,
    CafeReportFilterForm,
    CafeSupplierForm,
    ChequeForm,
    ConsumableItemForm,
    ConsumableMovementForm,
    CourseForm,
    EquipmentCategoryForm,
    EquipmentItemForm,
    EquipmentLoanForm,
    ExpenseForm,
    GradeImportForm,
    GuidanceCaseForm,
    GuidanceFollowUpForm,
    JournalEntryForm,
    OneDriveAppSettingsForm,
    RegistryReportForm,
    RoleForm,
    SectionForm,
    SectionResponsibleForm,
    StaffAssignmentForm,
    StudentForm,
    StudentImportForm,
    StudentTransferForm,
    SubjectForm,
    SystemConfigurationForm,
    TeacherForm,
    TeachingAssignmentForm,
    UserAccessForm,
    UserCreateForm,
)
from .cafeteria.forms import (
    CafeInventoryCutForm,
    CafeLocationForm,
    CafePhysicalCountsForm,
    CafePurchaseCorrectionForm,
    CafePurchaseEditLineFormSet,
    CafePurchaseForm,
    CafePurchaseLineFormSet,
    CafePurchaseReversalForm,
    CafeRevenueAdjustmentForm,
    CafeRevenueForm,
    CafeSaleConsumableUseForm,
    CafeStockAdjustmentForm,
    CafeTransferForm,
    CafeTransferLineFormSet,
    CafeWasteForm,
)
from .cafeteria.services import (
    close_inventory_cut,
    open_inventory_cut,
    post_purchase,
    post_transfer,
    record_cut_revenue,
    record_physical_count,
    record_sale_consumption,
    register_stock_adjustment,
    record_waste,
    reverse_purchase,
)
from .cafeteria.domain import (
    calculate_expected_revenue,
    calculate_gross_operating_profit,
)
from .importers import commit_student_import, read_student_rows_from_excel
from .models import (
    AdministrativeEmployee,
    Attendance,
    BankAccount,
    BankReconciliation,
    CafeCategory,
    CafeInventoryCut,
    CafeInventoryCutLine,
    CafeInventoryMovement,
    CafeLocation,
    CafeMovement,
    CafeProduct,
    CafePurchase,
    CafePurchaseLine,
    CafeRevenueClosure,
    CafeStockAdjustment,
    CafeStockBalance,
    CafeSupplier,
    CafeTransfer,
    CafeTransferLine,
    Cheque,
    City,
    Competency,
    ConsumableItem,
    ConsumableMovement,
    Course,
    EquipmentCategory,
    EquipmentItem,
    EquipmentLoan,
    EmployeePosition,
    Enrollment,
    Expense,
    Grade,
    GradeCompletion,
    GuidanceCase,
    GuidanceFollowUp,
    JournalEntry,
    LocalBackupJob,
    OneDriveAppSettings,
    OneDriveConnection,
    Province,
    RegistryReportConfiguration,
    Section,
    StaffAssignment,
    Student,
    Subject,
    SubjectCompetency,
    SystemConfiguration,
    Teacher,
    TeachingAssignment,
)
from .report_pdfs import build_final_act_pdf, build_guidance_case_pdf, build_periodic_report_pdf, build_rcf_reports_pdf
from .student_ordering import enrollment_order_key, student_order_key
from .subject_ordering import report_subject_order_key
from .backups import list_local_backups
from .onedrive import (
    OneDriveError,
    complete_auth_flow,
    create_auth_flow,
    disconnect_onedrive,
    save_application_settings,
)
from .tasks import create_local_backup_task


logger = logging.getLogger(__name__)
ADMIN_ROLE = "Administrador"
TEACHER_ROLE = "Docente"
READ_ROLE = "Consulta"
MANAGE_USERS = "core.manage_users_roles"
MANAGE_PEOPLE = "core.manage_people"
MANAGE_ACADEMIC = "core.manage_academic_setup"
VIEW_ALL_ACADEMIC = "core.view_all_academic"
VIEW_OWN_SECTIONS = "core.view_own_sections"
EDIT_GRADES = "core.edit_grades"
IMPORT_GRADES = "core.import_grades"
VIEW_GRADE_STATS = "core.view_grade_stats"
VIEW_ALL_SCHOOL_YEARS = "core.view_all_school_years"
# Coordinacion Administrativa
MANAGE_ADMIN_INVENTORY = "core.manage_admin_inventory"
MANAGE_ADMIN_CONSUMABLES = "core.manage_admin_consumables"
MANAGE_CAFETERIA = "core.manage_cafeteria"
MANAGE_ADMIN_FINANCE = "core.manage_admin_finance"
MANAGE_ADMIN_STAFF = "core.manage_admin_staff"
# Orientacion
MANAGE_GUIDANCE_CASES = "core.manage_guidance_cases"
VIEW_ALL_PEOPLE = "core.view_all_people"
# Coordinacion Academica
MANAGE_REGISTRY_REPORTS = "core.manage_registry_reports"


def has_role(user, role_name):
    return user.is_authenticated and user.groups.filter(name=role_name).exists()


def is_admin_user(user):
    return user.is_authenticated and (user.is_superuser or user.has_perm(MANAGE_USERS))


def is_teacher_user(user):
    return user.is_authenticated and user.has_perm(VIEW_OWN_SECTIONS) and hasattr(user, "teacher_profile")


def can_manage(user):
    return user.is_authenticated and (user.is_superuser or user.has_perm(MANAGE_USERS))


def can_manage_people(user):
    return user.is_authenticated and (user.is_superuser or user.has_perm(MANAGE_PEOPLE))


def can_manage_administration(user):
    return user.is_authenticated and (
        user.is_superuser
        or user.has_perm(MANAGE_PEOPLE)
        or user.has_perm(MANAGE_USERS)
        or user.has_perm(MANAGE_ADMIN_INVENTORY)
        or user.has_perm(MANAGE_ADMIN_CONSUMABLES)
        or user.has_perm(MANAGE_ADMIN_FINANCE)
        or user.has_perm(MANAGE_ADMIN_STAFF)
    )


def can_manage_guidance(user):
    return user.is_authenticated and (
        user.is_superuser
        or user.has_perm(MANAGE_PEOPLE)
        or user.has_perm(VIEW_ALL_ACADEMIC)
        or user.has_perm(VIEW_ALL_SCHOOL_YEARS)
        or user.has_perm(MANAGE_GUIDANCE_CASES)
        or hasattr(user, "teacher_profile")
    )


def visible_guidance_cases_for_user(user, school_year=None):
    school_year = school_year or default_school_year()
    queryset = GuidanceCase.objects.select_related("section", "section__course", "student", "assigned_to", "referred_by_teacher")
    queryset = queryset.filter(Q(section__school_year=school_year) | Q(section__isnull=True))
    if not user.is_authenticated:
        return queryset.none()
    teacher = getattr(user, "teacher_profile", None)
    if user.is_superuser or (teacher is None and (user.has_perm(MANAGE_PEOPLE) or user.has_perm(VIEW_ALL_ACADEMIC) or user.has_perm(VIEW_ALL_SCHOOL_YEARS) or user.has_perm(MANAGE_GUIDANCE_CASES))):
        return queryset
    section_ids = Section.objects.filter(
        Q(responsible=teacher)
        | Q(teaching_assignments__teacher=teacher, teaching_assignments__active=True)
    ).values("id")
    if teacher and teacher.is_guidance_counselor:
        return queryset.filter(Q(assigned_to=teacher) | Q(assigned_to__isnull=True, section_id__in=section_ids))
    if teacher:
        return queryset.filter(referred_by_teacher=teacher, section_id__in=section_ids)
    return queryset.none()


def can_user_work_in_section(user, section):
    if not user.is_authenticated:
        return False
    if user.is_superuser or user.has_perm(MANAGE_PEOPLE) or user.has_perm(VIEW_ALL_ACADEMIC) or user.has_perm(VIEW_ALL_SCHOOL_YEARS) or user.has_perm(VIEW_ALL_PEOPLE):
        return True
    teacher = getattr(user, "teacher_profile", None)
    if not teacher:
        return False
    return (
        section.responsible_id == teacher.pk
        or TeachingAssignment.objects.filter(teacher=teacher, section=section, active=True).exists()
    )


def can_register_guidance_followup(user, guidance_case=None):
    if not user.is_authenticated:
        return False
    if user.is_superuser or user.has_perm(MANAGE_PEOPLE) or user.has_perm(VIEW_ALL_ACADEMIC) or user.has_perm(VIEW_ALL_SCHOOL_YEARS) or user.has_perm(MANAGE_GUIDANCE_CASES):
        return True
    teacher = getattr(user, "teacher_profile", None)
    if not teacher or not teacher.is_guidance_counselor:
        return False
    if guidance_case is None:
        return True
    return guidance_case.assigned_to_id == teacher.pk


def can_print_guidance_case(user, guidance_case):
    if not user.is_authenticated:
        return False
    if user.is_superuser or user.has_perm(MANAGE_PEOPLE) or user.has_perm(VIEW_ALL_ACADEMIC) or user.has_perm(VIEW_ALL_SCHOOL_YEARS) or user.has_perm(MANAGE_GUIDANCE_CASES):
        return True
    teacher = getattr(user, "teacher_profile", None)
    return bool(teacher and teacher.is_guidance_counselor and guidance_case.assigned_to_id == teacher.pk)


def can_manage_academic(user):
    return user.is_authenticated and (user.is_superuser or user.has_perm(MANAGE_ACADEMIC))


def can_view_all_academic(user):
    return user.is_authenticated and (user.is_superuser or user.has_perm(VIEW_ALL_ACADEMIC))


def can_edit_grades(user):
    return user.is_authenticated and (user.is_superuser or user.has_perm(EDIT_GRADES))


def can_import_grades(user):
    return user.is_authenticated and (user.is_superuser or user.has_perm(IMPORT_GRADES))


def can_view_grade_stats(user):
    return user.is_authenticated and (user.is_superuser or user.has_perm(VIEW_GRADE_STATS))


def default_school_year():
    configuration = SystemConfiguration.get_solo()
    if configuration.current_school_year:
        return configuration.current_school_year
    return f"{date.today().year}-{date.today().year + 1}"


def can_filter_school_year(user):
    return user.is_authenticated and (
        user.is_superuser
        or user.has_perm(MANAGE_ACADEMIC)
        or user.has_perm(VIEW_ALL_ACADEMIC)
        or user.has_perm(VIEW_ALL_SCHOOL_YEARS)
    )


def is_guidance_counselor_user(user):
    return user.is_authenticated and hasattr(user, "teacher_profile") and user.teacher_profile.is_guidance_counselor


def is_registry_staff_user(user):
    return user.is_authenticated and user.has_perm(VIEW_ALL_SCHOOL_YEARS)


def can_manage_admin_inventory(user):
    return user.is_authenticated and (user.is_superuser or user.has_perm(MANAGE_ADMIN_INVENTORY))


def can_manage_admin_consumables(user):
    return user.is_authenticated and (user.is_superuser or user.has_perm(MANAGE_ADMIN_CONSUMABLES))


def can_manage_cafeteria(user):
    return user.is_authenticated and (user.is_superuser or user.has_perm(MANAGE_CAFETERIA))


def can_manage_admin_finance(user):
    return user.is_authenticated and (user.is_superuser or user.has_perm(MANAGE_ADMIN_FINANCE))


def can_manage_admin_staff(user):
    return user.is_authenticated and (user.is_superuser or user.has_perm(MANAGE_ADMIN_STAFF))


def can_manage_guidance_cases(user):
    return user.is_authenticated and (user.is_superuser or user.has_perm(MANAGE_GUIDANCE_CASES))


def can_view_all_people(user):
    return user.is_authenticated and (user.is_superuser or user.has_perm(VIEW_ALL_PEOPLE))


def can_manage_registry_reports(user):
    return user.is_authenticated and (user.is_superuser or user.has_perm(MANAGE_REGISTRY_REPORTS))


def selected_school_year(request):
    current_year = default_school_year()
    if can_filter_school_year(request.user):
        options = available_school_years()
        requested_year = (request.GET.get("school_year") or request.POST.get("school_year") or "").strip()
        if requested_year in options:
            request.session["selected_school_year"] = requested_year
            return requested_year
        saved_year = request.session.get("selected_school_year")
        if saved_year in options:
            return saved_year
    return current_year


def available_school_years():
    years = set(
        Section.objects.exclude(school_year="")
        .values_list("school_year", flat=True)
    )
    years.update(
        Enrollment.objects.exclude(school_year="")
        .values_list("school_year", flat=True)
    )
    years.add(default_school_year())
    return sorted(years, reverse=True)


def school_year_context(request):
    year = selected_school_year(request)
    return {
        "selected_school_year": year,
        "current_school_year": default_school_year(),
        "can_filter_school_year": can_filter_school_year(request.user),
        "school_year_options": available_school_years(),
    }


@login_required
def section_students_options(request):
    section_id = request.GET.get("section")
    students = []
    if section_id:
        section = get_object_or_404(Section, pk=section_id, active=True)
        if can_user_work_in_section(request.user, section) or can_manage_registry_reports(request.user):
            students = [
                {"id": student.id, "text": str(student)}
                for student in Student.objects.filter(
                    active=True,
                    enrollments__section=section,
                    enrollments__school_year=section.school_year or default_school_year(),
                    enrollments__active=True,
                )
                .distinct()
                .order_by("last_name", "first_name")
            ]
    return JsonResponse({"students": students})


@login_required
def course_sections_options(request):
    if not can_manage_people(request.user):
        return JsonResponse({"detail": "No autorizado."}, status=403)
    course_id = request.GET.get("course")
    school_year = request.GET.get("school_year") or default_school_year()
    sections = []
    if course_id:
        sections = [
            {"id": section.id, "text": section.name}
            for section in Section.objects.filter(
                course_id=course_id,
                school_year=school_year,
                active=True,
            ).order_by("name")
        ]
    return JsonResponse({"sections": sections})


@login_required
def birth_provinces_options(request):
    if not can_manage_people(request.user):
        return JsonResponse({"detail": "No autorizado."}, status=403)
    nationality_id = request.GET.get("nationality")
    provinces = []
    if nationality_id and nationality_id.isdigit():
        provinces = [
            {"id": province.id, "text": province.name}
            for province in Province.objects.filter(nationality_id=nationality_id).order_by("name")
        ]
    return JsonResponse({"provinces": provinces})


@login_required
def birth_cities_options(request):
    if not can_manage_people(request.user):
        return JsonResponse({"detail": "No autorizado."}, status=403)
    province_id = request.GET.get("province")
    cities = []
    if province_id and province_id.isdigit():
        cities = [
            {"id": city.id, "text": city.name}
            for city in City.objects.filter(province_id=province_id).order_by("name")
        ]
    return JsonResponse({"cities": cities})


@login_required
def employee_positions_options(request):
    if not can_manage_people(request.user):
        return JsonResponse({"detail": "No autorizado."}, status=403)
    employee_type_id = request.GET.get("employee_type")
    positions = []
    if employee_type_id:
        positions = [
            {"id": position.id, "text": position.name}
            for position in EmployeePosition.objects.filter(
                employee_type_id=employee_type_id
            ).order_by("name")
        ]
    return JsonResponse({"positions": positions})


def visible_assignments_for_user(user):
    queryset = TeachingAssignment.objects.filter(active=True).select_related(
        "section",
        "section__course",
        "subject",
        "teacher",
    )
    if can_view_all_academic(user):
        return queryset
    if is_teacher_user(user):
        return queryset.filter(teacher=user.teacher_profile)
    return queryset.none()


def visible_grades_for_user(user):
    assignments = visible_assignments_for_user(user)
    grade_filter = None
    for assignment in assignments:
        condition = Q(enrollment__section=assignment.section, subject=assignment.subject)
        grade_filter = condition if grade_filter is None else grade_filter | condition
    if grade_filter is None:
        return Grade.objects.none()
    return Grade.objects.filter(grade_filter).select_related(
        "enrollment__student",
        "enrollment__course",
        "enrollment__section",
        "subject__section",
        "subject__section__course",
        "subject",
    ).distinct()


class ManagementAccessMixin(LoginRequiredMixin, UserPassesTestMixin):
    def test_func(self):
        return can_manage(self.request.user)


class PeopleAccessMixin(LoginRequiredMixin, UserPassesTestMixin):
    def test_func(self):
        return can_manage_people(self.request.user) or can_view_all_people(self.request.user)


class AdministrationAccessMixin(LoginRequiredMixin, UserPassesTestMixin):
    def test_func(self):
        return can_manage_administration(self.request.user)


class CafeAccessMixin(AdministrationAccessMixin):
    def test_func(self):
        user = self.request.user
        return can_manage_people(user) or can_manage(user) or can_manage_cafeteria(user)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["cafe_module"] = True
        return context


class GuidanceAccessMixin(LoginRequiredMixin, UserPassesTestMixin):
    def test_func(self):
        return can_manage_guidance(self.request.user)


class AcademicSetupAccessMixin(LoginRequiredMixin, UserPassesTestMixin):
    def test_func(self):
        return can_manage_academic(self.request.user)


class AcademicAccessMixin(LoginRequiredMixin, UserPassesTestMixin):
    def test_func(self):
        return can_view_all_academic(self.request.user) or is_teacher_user(self.request.user)


@login_required
@require_http_methods(["GET", "POST"])
def local_backups(request):
    if not is_admin_user(request.user):
        raise PermissionDenied

    if request.method == "POST":
        job = LocalBackupJob.objects.create(
            requested_by=request.user,
            status=LocalBackupJob.QUEUED,
            message="Esperando a que un trabajador procese la solicitud.",
        )
        try:
            create_local_backup_task.delay(job.pk)
        except OperationalError as exc:
            job.status = LocalBackupJob.FAILED
            job.message = f"No se pudo enviar la solicitud al trabajador: {exc}"
            job.save(update_fields=["status", "message", "updated_at"])
            logger.exception(
                "No se pudo poner en cola el respaldo local solicitado por %s",
                request.user,
            )
            messages.error(request, job.message)
        else:
            messages.success(request, "Solicitud de respaldo enviada.")
        return redirect("core:local_backups")

    connection = OneDriveConnection.objects.first()
    try:
        backups = list_local_backups()
    except (OSError, ValueError, KeyError) as exc:
        logger.exception("No se pudo leer el listado de respaldos locales")
        messages.error(request, f"No se pudo leer la carpeta de respaldos: {exc}")
        backups = []
    jobs = list(LocalBackupJob.objects.select_related("requested_by")[:10])
    return render(
        request,
        "core/local_backups.html",
        {
            "backups": backups,
            "chunk_size_mb": settings.BACKUP_CHUNK_SIZE_BYTES // (1024 * 1024),
            "jobs": jobs,
            "onedrive_connection": connection,
            "has_active_jobs": any(
                job.status in {LocalBackupJob.QUEUED, LocalBackupJob.RUNNING}
                for job in jobs
            ),
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def onedrive_settings(request):
    if not is_admin_user(request.user):
        raise PermissionDenied

    configuration = OneDriveAppSettings.objects.filter(pk=1).first()
    if configuration:
        initial = {
            "client_id": configuration.client_id,
            "tenant_id": configuration.tenant_id,
            "redirect_uri": configuration.redirect_uri,
            "backup_folder": configuration.backup_folder,
        }
    else:
        initial = {
            "client_id": settings.ONEDRIVE_CLIENT_ID,
            "tenant_id": settings.ONEDRIVE_TENANT_ID,
            "redirect_uri": settings.ONEDRIVE_REDIRECT_URI,
            "backup_folder": settings.ONEDRIVE_BACKUP_FOLDER,
        }
    has_saved_secret = bool(
        (configuration and configuration.client_secret_encrypted)
        or settings.ONEDRIVE_CLIENT_SECRET
    )
    form = OneDriveAppSettingsForm(
        request.POST or None,
        initial=initial,
        has_saved_secret=has_saved_secret,
    )
    if request.method == "POST" and form.is_valid():
        try:
            _, identity_changed = save_application_settings(
                **form.cleaned_data,
            )
        except OneDriveError as exc:
            form.add_error(None, str(exc))
        else:
            if identity_changed:
                messages.success(
                    request,
                    "Credenciales guardadas. Vuelve a conectar OneDrive para autorizar la aplicacion.",
                )
            else:
                messages.success(request, "Configuracion de OneDrive guardada.")
            return redirect("core:local_backups")

    return render(
        request,
        "core/onedrive_settings.html",
        {
            "form": form,
            "has_saved_secret": has_saved_secret,
        },
    )


@login_required
@require_http_methods(["POST"])
def onedrive_connect(request):
    if not is_admin_user(request.user):
        raise PermissionDenied
    try:
        flow = create_auth_flow()
    except OneDriveError as exc:
        logger.exception("No se pudo iniciar la conexion de OneDrive")
        messages.error(request, str(exc))
        return redirect("core:local_backups")
    request.session["onedrive_auth_flow"] = flow
    return redirect(flow["auth_uri"])


@login_required
@require_http_methods(["GET"])
def onedrive_callback(request):
    if not is_admin_user(request.user):
        raise PermissionDenied
    flow = request.session.pop("onedrive_auth_flow", None)
    if not flow:
        messages.error(request, "La solicitud de conexion expiro; vuelva a intentarlo.")
        return redirect("core:local_backups")
    try:
        connection = complete_auth_flow(flow, request.GET.dict())
    except OneDriveError as exc:
        logger.exception("Microsoft Graph no pudo autorizar la cuenta OneDrive")
        messages.error(request, f"No se pudo conectar OneDrive: {exc}")
    else:
        messages.success(
            request,
            f"OneDrive conectado como {connection.account_username or 'cuenta institucional'}.",
        )
    return redirect("core:local_backups")


@login_required
@require_http_methods(["POST"])
def onedrive_disconnect(request):
    if not is_admin_user(request.user):
        raise PermissionDenied
    disconnect_onedrive()
    messages.success(request, "Se elimino la conexion local de OneDrive.")
    return redirect("core:local_backups")


@login_required
def dashboard(request):
    school_year = selected_school_year(request)
    if is_teacher_user(request.user) and not is_admin_user(request.user):
        assignments = visible_assignments_for_user(request.user).filter(section__school_year=school_year)
        context = {
            "teacher_mode": True,
            "assignment_count": assignments.count(),
            "section_count": assignments.values("section_id").distinct().count(),
            "grade_count": visible_grades_for_user(request.user).filter(enrollment__school_year=school_year).count(),
        }
        context.update(school_year_context(request))
        return render(request, "core/dashboard.html", context)

    context = {
        "student_count": Student.objects.filter(active=True, enrollments__school_year=school_year, enrollments__active=True).distinct().count(),
        "teacher_count": Teacher.objects.filter(active=True).count(),
        "employee_count": AdministrativeEmployee.objects.filter(active=True).count(),
        "course_count": Course.objects.filter(
            active=True,
        ).filter(Q(sections__school_year=school_year) | Q(enrollments__school_year=school_year)).distinct().count(),
        "section_count": Section.objects.filter(active=True, school_year=school_year).count(),
        "subject_count": Subject.objects.filter(section__school_year=school_year).count(),
        "assignment_count": TeachingAssignment.objects.filter(active=True, section__school_year=school_year).count(),
        "enrollment_count": Enrollment.objects.filter(active=True, school_year=school_year).count(),
        "grade_count": Grade.objects.filter(enrollment__school_year=school_year).count(),
    }
    context.update(school_year_context(request))
    return render(request, "core/dashboard.html", context)


class PersonListView(PeopleAccessMixin, ListView):
    template_name = "core/people_list.html"
    paginate_by = 20
    search_placeholder = "Buscar..."
    create_url_name = ""
    edit_url_name = ""
    section_label = ""

    def get_queryset(self):
        queryset = super().get_queryset()
        if not is_admin_user(self.request.user):
            queryset = queryset.filter(active=True)
        if can_view_all_people(self.request.user):
            pass
        elif not can_manage_people(self.request.user):
            return queryset.none()
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = queryset.filter(
                Q(first_name__icontains=query)
                | Q(last_name__icontains=query)
                | Q(document_id__icontains=query)
                | Q(email__icontains=query)
            )
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(school_year_context(self.request))
        context["query"] = self.request.GET.get("q", "").strip()
        context["title"] = self.title
        context["section_label"] = self.section_label
        context["create_url_name"] = self.create_url_name
        context["edit_url_name"] = self.edit_url_name
        context["import_url_name"] = getattr(self, "import_url_name", "")
        context["delete_url_name"] = getattr(self, "delete_url_name", "")
        context["transfer_url_name"] = getattr(self, "transfer_url_name", "") if can_manage_people(self.request.user) else ""
        context["search_placeholder"] = self.search_placeholder
        return context


def teacher_order_key(teacher):
    surname = (teacher.last_name or "").strip().split(" ", 1)[0]

    def normalize(value):
        return "".join(
            char for char in unicodedata.normalize("NFKD", value.casefold())
            if not unicodedata.combining(char)
        )
    return normalize(surname), normalize(teacher.last_name), normalize(teacher.first_name), teacher.pk


def section_order_numbers(school_year):
    enrollments = Enrollment.objects.filter(
        school_year=school_year, active=True, section__isnull=False,
    ).select_related("student")
    by_section = {}
    for enrollment in enrollments:
        by_section.setdefault(enrollment.section_id, []).append(enrollment)
    numbers = {}
    for members in by_section.values():
        for number, enrollment in enumerate(sorted(members, key=enrollment_order_key), 1):
            numbers[enrollment.pk] = number
    return numbers


class PersonCreateView(PeopleAccessMixin, CreateView):
    template_name = "core/person_form.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = self.title
        context["cancel_url_name"] = self.cancel_url_name
        return context


class PersonUpdateView(PeopleAccessMixin, UpdateView):
    template_name = "core/person_form.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = self.title
        context["cancel_url_name"] = self.cancel_url_name
        return context


class AcademicListView(AcademicSetupAccessMixin, ListView):
    template_name = "core/academic_list.html"
    paginate_by = 20
    search_placeholder = "Buscar..."
    create_url_name = ""
    edit_url_name = ""
    section_label = "Gestion academica"
    columns = []

    def get_queryset(self):
        queryset = super().get_queryset()
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = self.apply_search(queryset, query)
        return queryset

    def apply_search(self, queryset, query):
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(school_year_context(self.request))
        context["query"] = self.request.GET.get("q", "").strip()
        context["title"] = self.title
        context["section_label"] = self.section_label
        context["create_url_name"] = self.create_url_name
        context["edit_url_name"] = self.edit_url_name
        context["delete_url_name"] = getattr(self, "delete_url_name", "")
        context["columns"] = self.columns
        context["row_actions"] = getattr(self, "row_actions", [])
        context["search_placeholder"] = self.search_placeholder
        return context


class AcademicCreateView(AcademicSetupAccessMixin, CreateView):
    template_name = "core/academic_form.html"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["school_year"] = selected_school_year(self.request)
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(school_year_context(self.request))
        context["title"] = self.title
        context["cancel_url_name"] = self.cancel_url_name
        return context


class AcademicUpdateView(AcademicSetupAccessMixin, UpdateView):
    template_name = "core/academic_form.html"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["school_year"] = selected_school_year(self.request)
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(school_year_context(self.request))
        context["title"] = self.title
        context["cancel_url_name"] = self.cancel_url_name
        return context


class AcademicDeleteView(AcademicSetupAccessMixin, DeleteView):
    template_name = "core/confirm_delete.html"
    title = "Eliminar registro"
    cancel_url_name = ""
    protected_message = "No se puede eliminar este registro porque tiene informacion relacionada."

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = self.title
        context["cancel_url_name"] = self.cancel_url_name
        context["related_summary"] = self.get_related_summary()
        return context

    def get_related_summary(self):
        return []

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        try:
            self.object.delete()
        except ProtectedError as error:
            related_types = Counter(
                related_object._meta.verbose_name
                for related_object in error.protected_objects
            )
            related_detail = ", ".join(
                f"{label}: {count}" for label, count in sorted(related_types.items())
            )
            messages.error(
                request,
                f"{self.protected_message} Relaciones que lo impiden: {related_detail}.",
            )
            return redirect(self.success_url)
        messages.success(request, "Registro eliminado correctamente.")
        return redirect(self.success_url)


class AdministrationListView(AdministrationAccessMixin, ListView):
    template_name = "core/academic_list.html"
    paginate_by = 20
    search_placeholder = "Buscar..."
    create_url_name = ""
    edit_url_name = ""
    section_label = "Administracion"
    columns = []

    def get_queryset(self):
        queryset = super().get_queryset()
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = self.apply_search(queryset, query)
        return queryset

    def apply_search(self, queryset, query):
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(school_year_context(self.request))
        context["query"] = self.request.GET.get("q", "").strip()
        context["title"] = self.title
        context["section_label"] = self.section_label
        context["create_url_name"] = self.create_url_name
        context["edit_url_name"] = self.edit_url_name
        context["search_placeholder"] = self.search_placeholder
        context["columns"] = self.columns
        return context


class AdministrationCreateView(AdministrationAccessMixin, CreateView):
    template_name = "core/academic_form.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = self.title
        context["cancel_url_name"] = self.cancel_url_name
        return context


class AdministrationUpdateView(AdministrationAccessMixin, UpdateView):
    template_name = "core/academic_form.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = self.title
        context["cancel_url_name"] = self.cancel_url_name
        return context


class GuidanceListView(GuidanceAccessMixin, ListView):
    template_name = "core/academic_list.html"
    paginate_by = 20
    search_placeholder = "Buscar..."
    create_url_name = ""
    edit_url_name = ""
    section_label = "Orientacion y psicologia"
    columns = []
    row_actions = []

    def get_queryset(self):
        queryset = super().get_queryset()
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = self.apply_search(queryset, query)
        return queryset

    def apply_search(self, queryset, query):
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(school_year_context(self.request))
        context["query"] = self.request.GET.get("q", "").strip()
        context["title"] = self.title
        context["section_label"] = self.section_label
        context["create_url_name"] = self.create_url_name
        context["edit_url_name"] = self.edit_url_name
        context["search_placeholder"] = self.search_placeholder
        context["columns"] = self.columns
        context["row_actions"] = self.row_actions
        return context


class GuidanceCreateView(GuidanceAccessMixin, CreateView):
    template_name = "core/academic_form.html"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = self.title
        context["cancel_url_name"] = self.cancel_url_name
        context["load_section_students"] = isinstance(context.get("form"), GuidanceCaseForm)
        return context


class GuidanceUpdateView(GuidanceAccessMixin, UpdateView):
    template_name = "core/academic_form.html"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = self.title
        context["cancel_url_name"] = self.cancel_url_name
        context["load_section_students"] = isinstance(context.get("form"), GuidanceCaseForm)
        return context


class StudentListView(PersonListView):
    model = Student
    title = "Estudiantes"
    section_label = "Gestion de estudiantes"
    create_url_name = "core:student_create"
    edit_url_name = "core:student_update"
    delete_url_name = "core:student_delete"
    transfer_url_name = "core:student_transfer"
    import_url_name = "core:student_import"
    search_placeholder = "Buscar por nombre, cedula o correo"

    def get_queryset(self):
        queryset = super().get_queryset()
        if not can_view_all_people(self.request.user):
            queryset = queryset.filter(enrollments__school_year=selected_school_year(self.request), enrollments__active=True).distinct()
        return sorted(queryset, key=student_order_key)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["show_school_year_filter"] = True
        students = context["object_list"]
        numbers = section_order_numbers(selected_school_year(self.request))
        enrollments = Enrollment.objects.filter(
            student_id__in=[student.pk for student in students],
            school_year=selected_school_year(self.request), active=True, section__isnull=False,
        ).select_related("section", "section__course").order_by("section__course__name", "section__name")
        by_student = {}
        for enrollment in enrollments:
            by_student.setdefault(enrollment.student_id, enrollment)
        for student in students:
            enrollment = by_student.get(student.pk)
            student.order_number = numbers.get(enrollment.pk) if enrollment else None
            student.current_section = enrollment.section if enrollment else None
        return context


class StudentCreateView(PersonCreateView):
    model = Student
    form_class = StudentForm
    title = "Nuevo estudiante"
    success_url = reverse_lazy("core:student_list")
    cancel_url_name = "core:student_list"


class StudentUpdateView(PersonUpdateView):
    model = Student
    form_class = StudentForm
    title = "Editar estudiante"
    success_url = reverse_lazy("core:student_list")
    cancel_url_name = "core:student_list"


class StudentDeleteView(PeopleAccessMixin, DeleteView):
    model = Student
    template_name = "core/confirm_delete.html"
    title = "Eliminar estudiante"
    success_url = reverse_lazy("core:student_list")
    cancel_url_name = "core:student_list"
    protected_message = "No se puede eliminar este estudiante porque tiene inscripciones, calificaciones o casos de orientacion relacionados."

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = self.title
        context["cancel_url_name"] = self.cancel_url_name
        context["related_summary"] = [
            ("Inscripciones", self.object.enrollments.count()),
            ("Calificaciones", Grade.objects.filter(enrollment__student=self.object).count()),
            ("Asistencias", Attendance.objects.filter(enrollment__student=self.object).count()),
            ("Casos de orientacion", self.object.guidance_cases.count()),
        ]
        return context

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        try:
            self.object.delete()
        except ProtectedError:
            messages.error(request, self.protected_message)
            return redirect(self.success_url)
        messages.success(request, "Estudiante eliminado correctamente.")
        return redirect(self.success_url)


class StudentTransferView(PeopleAccessMixin, View):
    template_name = "core/student_transfer.html"

    def test_func(self):
        return can_manage_people(self.request.user)

    def get_student(self):
        return get_object_or_404(Student, pk=self.kwargs["pk"])

    def get_current_enrollment(self, student):
        school_year = selected_school_year(self.request)
        return Enrollment.objects.filter(
            student=student,
            school_year=school_year,
            active=True,
        ).select_related("course", "section").first()

    def get_redirect_target(self):
        next_url = self.request.POST.get("next") or self.request.GET.get("next")
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={self.request.get_host()}):
            return next_url
        return reverse("core:student_list")

    def get(self, request, *args, **kwargs):
        student = self.get_student()
        enrollment = self.get_current_enrollment(student)
        school_year = selected_school_year(request)
        redirect_url = self.get_redirect_target()

        form = StudentTransferForm(
            school_year=school_year,
            initial={
                "course": enrollment.course_id,
                "section": enrollment.section_id,
            } if enrollment else None,
        )
        return render(request, self.template_name, {
            "student": student,
            "enrollment": enrollment,
            "form": form,
            "school_year": school_year,
            "next_url": request.GET.get("next", ""),
            "cancel_url": redirect_url,
        })

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        student = self.get_student()
        enrollment = self.get_current_enrollment(student)
        school_year = selected_school_year(request)
        redirect_url = self.get_redirect_target()

        form = StudentTransferForm(request.POST, school_year=school_year)

        if form.is_valid():
            new_course = form.cleaned_data["course"]
            new_section = form.cleaned_data["section"]

            if enrollment and new_course.pk == enrollment.course_id and (new_section or None) == enrollment.section:
                messages.warning(request, "El estudiante ya esta inscrito en ese curso/seccion.")
                return redirect(redirect_url)

            old_label = str(enrollment.section or enrollment.course) if enrollment else None

            if enrollment and new_course.pk == enrollment.course_id:
                if enrollment.section_id != (new_section.pk if new_section else None):
                    enrollment.list_order = None
                enrollment.section = new_section
                enrollment.active = True
                enrollment.save(update_fields=["section", "active", "list_order", "updated_at"])
                target_enrollment = enrollment
            else:
                new_enrollment, created = Enrollment.objects.get_or_create(
                    student=student,
                    course=new_course,
                    school_year=school_year,
                    defaults={"section": new_section, "active": True},
                )
                if not created:
                    if new_enrollment.section_id != (new_section.pk if new_section else None):
                        new_enrollment.list_order = None
                    new_enrollment.section = new_section
                    new_enrollment.active = True
                    new_enrollment.save(update_fields=["section", "active", "list_order", "updated_at"])

                if enrollment:
                    enrollment.active = False
                    enrollment.save(update_fields=["active", "updated_at"])
                target_enrollment = new_enrollment

            Enrollment.objects.filter(
                student=student,
                school_year=school_year,
            ).exclude(pk=target_enrollment.pk).update(active=False)

            if enrollment and new_section and new_course.pk == enrollment.course_id:
                new_subjects = {s.name.strip().lower(): s for s in Subject.objects.filter(section=new_section)}
                for grade in target_enrollment.grades.select_related("subject"):
                    if grade.subject and grade.subject.section_id != new_section.pk:
                        matching = new_subjects.get(grade.subject.name.strip().lower())
                        if matching and not Grade.objects.filter(
                            enrollment=target_enrollment,
                            subject=matching,
                            subject_competency=grade.subject_competency,
                        ).exists():
                            grade.subject = matching
                            grade.save(update_fields=["subject", "updated_at"])
                for gc in target_enrollment.grade_completions.select_related("subject"):
                    if gc.subject and gc.subject.section_id != new_section.pk:
                        matching = new_subjects.get(gc.subject.name.strip().lower())
                        if matching and not GradeCompletion.objects.filter(
                            enrollment=target_enrollment,
                            subject=matching,
                        ).exists():
                            gc.subject = matching
                            gc.save(update_fields=["subject", "updated_at"])

            target_label = str(new_section or new_course)
            if old_label:
                messages.success(request, f"{student} transferido de {old_label} a {target_label}.")
            else:
                messages.success(request, f"{student} inscrito en {target_label}.")
            return redirect(redirect_url)

        return render(request, self.template_name, {
            "student": student,
            "enrollment": enrollment,
            "form": form,
            "school_year": school_year,
            "next_url": request.POST.get("next") or request.GET.get("next", ""),
            "cancel_url": redirect_url,
        })


class StudentImportView(LoginRequiredMixin, View):
    template_name = "core/student_import.html"
    session_key = "student_import_preview"

    def get(self, request):
        form = StudentImportForm()
        request.session.pop(self.session_key, None)
        return render(request, self.template_name, {"form": form, "preview": None, "result": None})

    def post(self, request):
        action = request.POST.get("action", "preview")

        if action == "cancel":
            request.session.pop(self.session_key, None)
            form = StudentImportForm()
            return render(request, self.template_name, {"form": form, "preview": None, "result": None})

        if action == "confirm":
            saved_preview = request.session.get(self.session_key)
            if not saved_preview:
                form = StudentImportForm()
                form.add_error(None, "No hay una vista previa pendiente. Selecciona el archivo nuevamente.")
                return render(request, self.template_name, {"form": form, "preview": None, "result": None})

            result = commit_student_import(
                saved_preview["rows"],
                school_year=saved_preview["school_year"],
                update_existing=saved_preview["update_existing"],
            )
            request.session.pop(self.session_key, None)
            form = StudentImportForm()
            return render(request, self.template_name, {"form": form, "preview": None, "result": result})

        form = StudentImportForm(request.POST, request.FILES)
        if form.is_valid():
            preview = read_student_rows_from_excel(
                form.cleaned_data["excel_file"],
                update_existing=form.cleaned_data["update_existing"],
            )
            if not preview.rows:
                return render(request, self.template_name, {"form": form, "preview": preview, "result": None})

            request.session[self.session_key] = {
                "rows": preview.rows,
                "school_year": form.cleaned_data["school_year"],
                "update_existing": form.cleaned_data["update_existing"],
            }
            request.session.modified = True
            return render(request, self.template_name, {"form": form, "preview": preview, "result": None})

        return render(request, self.template_name, {"form": form, "preview": None, "result": None})


class CourseListView(AcademicListView):
    model = Course
    title = "Cursos"
    create_url_name = "core:course_create"
    edit_url_name = "core:course_update"
    search_placeholder = "Buscar curso"
    columns = [
        ("name", "Curso"),
        ("responsible", "Responsable"),
        ("active", "Estado"),
        ("students", "Estudiantes"),
    ]
    row_actions = [
        ("Editar", "core:course_update"),
        ("Eliminar", "core:course_delete"),
    ]

    def get_queryset(self):
        school_year = selected_school_year(self.request)
        queryset = Course.objects.select_related("responsible").filter(
            Q(sections__school_year=school_year) | Q(enrollments__school_year=school_year)
        ).distinct()
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = self.apply_search(queryset, query)
        return queryset

    def apply_search(self, queryset, query):
        return queryset.filter(
            Q(name__icontains=query)
            | Q(responsible__first_name__icontains=query)
            | Q(responsible__last_name__icontains=query)
        )


class CourseCreateView(AcademicCreateView):
    model = Course
    form_class = CourseForm
    title = "Nuevo curso"
    success_url = reverse_lazy("core:course_list")
    cancel_url_name = "core:course_list"


class CourseUpdateView(AcademicUpdateView):
    model = Course
    form_class = CourseForm
    title = "Editar curso"
    success_url = reverse_lazy("core:course_list")
    cancel_url_name = "core:course_list"


class CourseDeleteView(AcademicDeleteView):
    model = Course
    title = "Eliminar curso"
    success_url = reverse_lazy("core:course_list")
    cancel_url_name = "core:course_list"
    protected_message = "No se puede eliminar este curso porque tiene inscripciones o asignaturas relacionadas."

    def get_related_summary(self):
        return [
            ("Secciones", self.object.sections.count()),
            ("Asignaturas", Subject.objects.filter(section__course=self.object).count()),
            ("Inscripciones", self.object.enrollments.count()),
        ]


class CourseStudentsView(AcademicSetupAccessMixin, ListView):
    template_name = "core/enrollment_students.html"
    paginate_by = 30

    def get_queryset(self):
        self.course = Course.objects.get(pk=self.kwargs["pk"])
        queryset = Enrollment.objects.filter(
            course=self.course,
            school_year=selected_school_year(self.request),
            active=True,
        ).select_related("student", "course", "section")
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = queryset.filter(
                Q(student__first_name__icontains=query)
                | Q(student__last_name__icontains=query)
                | Q(student__document_id__icontains=query)
                | Q(section__name__icontains=query)
            )
        return sorted(queryset, key=lambda enrollment: (
            enrollment.section.name if enrollment.section else "\uffff",
            enrollment_order_key(enrollment),
        ))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        numbers = section_order_numbers(selected_school_year(self.request))
        for enrollment in context["object_list"]:
            enrollment.order_number = numbers.get(enrollment.pk)
        context["query"] = self.request.GET.get("q", "").strip()
        context.update(school_year_context(self.request))
        context["title"] = f"Estudiantes del curso {self.course}"
        context["group_label"] = "Curso"
        context["group_value"] = self.course
        context["back_url_name"] = "core:course_list"
        return context


class SectionListView(AcademicListView):
    model = Section
    title = "Secciones"
    create_url_name = "core:section_create"
    edit_url_name = "core:section_update"
    search_placeholder = "Buscar por curso, seccion, ano o docente"
    columns = [
        ("course", "Curso"),
        ("name", "Seccion"),
        ("school_year", "Ano escolar"),
        ("responsible", "Maestro encargado"),
        ("active", "Estado"),
        ("students", "Estudiantes"),
        ("assignments", "Asignaturas/docentes"),
    ]
    row_actions = [
        ("Asignar maestro", "core:section_responsible"),
        ("Editar", "core:section_update"),
        ("Eliminar", "core:section_delete"),
    ]

    def get_queryset(self):
        queryset = Section.objects.filter(school_year=selected_school_year(self.request)).select_related("course", "responsible")
        try:
            teacher_id = int(self.request.GET.get("teacher", ""))
        except (TypeError, ValueError):
            teacher_id = None
        if teacher_id:
            queryset = queryset.filter(
                Q(responsible_id=teacher_id)
                | Q(teaching_assignments__teacher_id=teacher_id, teaching_assignments__active=True)
            ).distinct()
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = self.apply_search(queryset, query)
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        school_year = selected_school_year(self.request)
        context["teacher_filter_options"] = (
            Teacher.objects.filter(active=True)
            .filter(
                Q(sections__school_year=school_year)
                | Q(teaching_assignments__section__school_year=school_year, teaching_assignments__active=True)
            )
            .distinct()
            .order_by("last_name", "first_name")
        )
        try:
            context["selected_teacher_id"] = int(self.request.GET.get("teacher", ""))
        except (TypeError, ValueError):
            context["selected_teacher_id"] = None
        return context

    def apply_search(self, queryset, query):
        return queryset.filter(
            Q(name__icontains=query)
            | Q(course__name__icontains=query)
            | Q(school_year__icontains=query)
            | Q(responsible__first_name__icontains=query)
            | Q(responsible__last_name__icontains=query)
        )


class SectionCreateView(AcademicCreateView):
    model = Section
    form_class = SectionForm
    title = "Nueva seccion"
    success_url = reverse_lazy("core:section_list")
    cancel_url_name = "core:section_list"

    def form_valid(self, form):
        response = super().form_valid(form)
        section = self.object
        if not section.subjects.exists():
            source_section = (
                Section.objects.filter(course=section.course, name=section.name, subjects__isnull=False)
                .exclude(pk=section.pk)
                .distinct()
                .order_by("-school_year", "-pk")
                .first()
            )
            if not source_section:
                source_section = (
                    Section.objects.filter(course=section.course, subjects__isnull=False)
                    .exclude(pk=section.pk)
                    .distinct()
                    .order_by("-school_year", "name", "-pk")
                    .first()
                )
            if source_section:
                copied = 0
                for source_subject in source_section.subjects.prefetch_related("subject_competencies").all():
                    subject = Subject.objects.create(
                        section=section,
                        name=source_subject.name,
                        weekly_hours=source_subject.weekly_hours,
                        responsible=source_subject.responsible,
                        include_in_registry_reports=source_subject.include_in_registry_reports,
                    )
                    SubjectCompetency.objects.bulk_create(
                        [
                            SubjectCompetency(subject=subject, competency=item.competency)
                            for item in source_subject.subject_competencies.all()
                        ],
                        ignore_conflicts=True,
                    )
                    copied += 1
                messages.success(
                    self.request,
                    f"Se copiaron {copied} materias desde {source_section.school_year} para mantener el plan del curso.",
                )
        return response


class SectionUpdateView(AcademicUpdateView):
    model = Section
    form_class = SectionForm
    title = "Editar seccion"
    success_url = reverse_lazy("core:section_list")
    cancel_url_name = "core:section_list"


class SectionResponsibleUpdateView(AcademicUpdateView):
    model = Section
    form_class = SectionResponsibleForm
    title = "Asignar maestro encargado"
    success_url = reverse_lazy("core:section_list")
    cancel_url_name = "core:section_list"

    def form_valid(self, form):
        messages.success(self.request, "Maestro encargado asignado correctamente.")
        return super().form_valid(form)


class SectionDeleteView(AcademicDeleteView):
    model = Section
    title = "Eliminar seccion"
    success_url = reverse_lazy("core:section_list")
    cancel_url_name = "core:section_list"

    def get_related_summary(self):
        return [
            ("Asignaturas", self.object.subjects.count()),
            ("Estudiantes inscritos", self.object.enrollments.count()),
            ("Asignaciones docentes", self.object.teaching_assignments.count()),
        ]


class SectionStudentsView(AcademicSetupAccessMixin, ListView):
    template_name = "core/enrollment_students.html"
    paginate_by = 30

    def get_queryset(self):
        self.section = Section.objects.select_related("course").get(
            pk=self.kwargs["pk"],
            school_year=selected_school_year(self.request),
        )
        queryset = Enrollment.objects.filter(
            section=self.section,
            school_year=selected_school_year(self.request),
            active=True,
        ).select_related("student", "course", "section")
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = queryset.filter(
                Q(student__first_name__icontains=query)
                | Q(student__last_name__icontains=query)
                | Q(student__document_id__icontains=query)
            )
        return sorted(queryset, key=enrollment_order_key)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        numbers = section_order_numbers(selected_school_year(self.request))
        for enrollment in context["object_list"]:
            enrollment.order_number = numbers.get(enrollment.pk)
        context["query"] = self.request.GET.get("q", "").strip()
        context.update(school_year_context(self.request))
        context["title"] = f"Estudiantes de la seccion {self.section}"
        context["group_label"] = "Seccion"
        context["group_value"] = self.section
        context["back_url_name"] = "core:section_list"
        return context


class SectionStudentOrderView(AcademicSetupAccessMixin, View):
    template_name = "core/section_student_order.html"

    def get_section(self):
        return get_object_or_404(
            Section.objects.select_related("course"),
            pk=self.kwargs["pk"],
            school_year=selected_school_year(self.request),
        )

    def get_enrollments(self, section, *, lock=False):
        enrollments = Enrollment.objects.filter(
            section=section,
            school_year=section.school_year,
            active=True,
        ).select_related("student")
        if lock:
            enrollments = enrollments.select_for_update()
        return sorted(enrollments, key=enrollment_order_key)

    def get(self, request, *args, **kwargs):
        section = self.get_section()
        return render(
            request,
            self.template_name,
            {
                "section": section,
                "enrollments": self.get_enrollments(section),
            },
        )

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        section = self.get_section()
        enrollments = self.get_enrollments(section, lock=True)
        posted_ids = request.POST.getlist("enrollment_ids")
        current_ids = {str(enrollment.pk) for enrollment in enrollments}
        if len(posted_ids) != len(current_ids) or set(posted_ids) != current_ids:
            messages.error(request, "La lista cambio mientras la editabas. Vuelve a cargarla antes de guardar.")
            return redirect("core:section_student_order", pk=section.pk)

        enrollments_by_id = {str(enrollment.pk): enrollment for enrollment in enrollments}
        for list_order, enrollment_id in enumerate(posted_ids, start=1):
            enrollment = enrollments_by_id[enrollment_id]
            enrollment.list_order = list_order
            enrollment.save(update_fields=["list_order", "updated_at"])

        messages.success(request, f"El orden de {len(enrollments)} estudiantes se guardo correctamente.")
        return redirect("core:section_students", pk=section.pk)


def course_number(course):
    digits = "".join(ch for ch in course.name if ch.isdigit())
    return int(digits) if digits else None


def previous_course_for_course(course):
    number = course_number(course)
    if not number or number <= 1:
        return None
    return Course.objects.filter(name=str(number - 1)).first()


def default_school_year_for_course(course):
    school_year = (
        course.sections.exclude(school_year="")
        .filter(school_year=default_school_year())
        .order_by("name")
        .values_list("school_year", flat=True)
        .first()
    )
    return school_year or default_school_year()


class SectionEnrollmentView(AcademicSetupAccessMixin, View):
    template_name = "core/section_enrollment.html"

    def get_section(self):
        return get_object_or_404(
            Section.objects.select_related("course").filter(active=True, course__active=True),
            pk=self.kwargs["pk"],
            school_year=selected_school_year(self.request),
        )

    def get_candidates(self, course, school_year):
        already_enrolled = Enrollment.objects.filter(
            school_year=school_year,
            active=True,
        ).values("student_id")
        filters = Q(new_admission=True)
        previous_course = previous_course_for_course(course)
        if previous_course:
            filters |= Q(
                promoted=True,
                enrollments__course=previous_course,
                enrollments__active=True,
            )

        queryset = (
            Student.objects.filter(active=True)
            .filter(filters)
            .exclude(pk__in=already_enrolled)
            .distinct()
            .order_by("last_name", "first_name", "id")
        )
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = queryset.filter(
                Q(first_name__icontains=query)
                | Q(last_name__icontains=query)
                | Q(document_id__icontains=query)
                | Q(sigerd_id__icontains=query)
        )
        return queryset

    def render_page(self, request, section):
        candidates = self.get_candidates(section.course, section.school_year)
        return render(
            request,
            self.template_name,
            {
                "section": section,
                "school_year": section.school_year,
                "previous_course": previous_course_for_course(section.course),
                "query": request.GET.get("q", "").strip(),
                "candidates": candidates[:200],
                "candidate_count": candidates.count(),
            },
        )

    def get(self, request, *args, **kwargs):
        return self.render_page(request, self.get_section())

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        section = self.get_section()
        course = section.course
        school_year = section.school_year
        student_ids = request.POST.getlist("students")
        if not student_ids:
            messages.error(request, "Selecciona al menos un estudiante para inscribir.")
            return self.render_page(request, section)

        candidate_ids = set(str(pk) for pk in self.get_candidates(course, school_year).values_list("pk", flat=True))
        selected_ids = [student_id for student_id in student_ids if student_id in candidate_ids]
        students = Student.objects.filter(pk__in=selected_ids, active=True)
        enrolled_count = 0
        for student in students:
            enrollment, created = Enrollment.objects.get_or_create(
                student=student,
                course=course,
                school_year=school_year,
                defaults={"active": True, "section": section},
            )
            if not created:
                if enrollment.section_id != section.pk:
                    enrollment.list_order = None
                enrollment.active = True
                enrollment.section = section
                enrollment.save(update_fields=["active", "section", "list_order"])

            student.promoted = False
            student.new_admission = False
            student.save(update_fields=["promoted", "new_admission"])
            enrolled_count += 1

        messages.success(request, f"Se inscribieron {enrolled_count} estudiantes en la seccion {section}.")
        return redirect("core:section_students", pk=section.pk)


class CourseEnrollmentView(AcademicSetupAccessMixin, View):
    def get(self, request, *args, **kwargs):
        return redirect("core:section_list")


class SectionAttendanceView(AcademicAccessMixin, View):
    template_name = "core/section_attendance.html"

    def get_section(self):
        section_queryset = Section.objects.select_related("course").filter(school_year=selected_school_year(self.request))
        if not can_view_all_academic(self.request.user):
            section_ids = visible_assignments_for_user(self.request.user).values("section_id")
            section_queryset = section_queryset.filter(pk__in=section_ids)
        return get_object_or_404(section_queryset, pk=self.kwargs["pk"])

    def get_attendance_date(self):
        raw_date = self.request.GET.get("date") or self.request.POST.get("date")
        if raw_date:
            try:
                return date.fromisoformat(raw_date)
            except ValueError:
                return date.today()
        return date.today()

    def get_enrollments(self, section):
        enrollments = (
            Enrollment.objects.filter(
                section=section,
                school_year=section.school_year,
                active=True,
            )
            .select_related("student")
            .order_by("student__last_name", "student__first_name", "student__id")
        )
        return sorted(enrollments, key=enrollment_order_key)

    def build_rows(self, section, attendance_date):
        enrollments = self.get_enrollments(section)
        order_numbers = section_order_numbers(section.school_year)
        attendance_by_enrollment = {
            attendance.enrollment_id: attendance
            for attendance in Attendance.objects.filter(enrollment__in=enrollments, date=attendance_date)
        }
        rows = []
        for enrollment in enrollments:
            attendance = attendance_by_enrollment.get(enrollment.id)
            rows.append(
                {
                    "enrollment": enrollment,
                    "order_number": order_numbers.get(enrollment.pk),
                    "attendance": attendance,
                    "status": attendance.status if attendance else Attendance.PRESENT,
                    "note": attendance.note if attendance else "",
                }
            )
        return rows

    def render_page(self, request, section, attendance_date):
        rows = self.build_rows(section, attendance_date)
        status_counts = {choice: 0 for choice, _ in Attendance.STATUS_CHOICES}
        for row in rows:
            status_counts[row["status"]] = status_counts.get(row["status"], 0) + 1
        return render(
            request,
            self.template_name,
            {
                "section": section,
                "attendance_date": attendance_date,
                "rows": rows,
                "status_choices": Attendance.STATUS_CHOICES,
                "status_counts": status_counts,
            },
        )

    def get(self, request, *args, **kwargs):
        section = self.get_section()
        return self.render_page(request, section, self.get_attendance_date())

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        section = self.get_section()
        attendance_date = self.get_attendance_date()
        enrollments = self.get_enrollments(section)
        saved_count = 0

        for enrollment in enrollments:
            status = request.POST.get(f"status_{enrollment.id}", Attendance.PRESENT)
            if status not in dict(Attendance.STATUS_CHOICES):
                status = Attendance.PRESENT
            note = request.POST.get(f"note_{enrollment.id}", "").strip()[:160]
            Attendance.objects.update_or_create(
                enrollment=enrollment,
                date=attendance_date,
                defaults={
                    "status": status,
                    "note": note,
                    "recorded_by": request.user,
                },
            )
            saved_count += 1

        messages.success(request, f"Asistencia guardada para {saved_count} estudiantes.")
        return redirect(f"{request.path}?date={attendance_date.isoformat()}")


class SectionTeachingAssignmentsView(AcademicSetupAccessMixin, ListView):
    template_name = "core/section_assignments.html"
    paginate_by = 30

    def get_queryset(self):
        self.section = Section.objects.select_related("course", "responsible").get(
            pk=self.kwargs["pk"],
            school_year=selected_school_year(self.request),
        )
        queryset = TeachingAssignment.objects.filter(section=self.section).select_related(
            "section",
            "section__course",
            "subject",
            "teacher",
        )
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = queryset.filter(
                Q(subject__name__icontains=query)
                | Q(teacher__first_name__icontains=query)
                | Q(teacher__last_name__icontains=query)
            )
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(school_year_context(self.request))
        context["query"] = self.request.GET.get("q", "").strip()
        context["section"] = self.section
        context["title"] = f"Docencia de la seccion {self.section}"
        return context


class SubjectListView(AcademicListView):
    model = Subject
    title = "Asignaturas"
    create_url_name = "core:subject_create"
    edit_url_name = "core:subject_update"
    search_placeholder = "Buscar por asignatura, seccion, curso o responsable"
    columns = [
        ("name", "Asignatura"),
        ("section", "Seccion"),
        ("weekly_hours", "Horas"),
        ("responsible", "Responsable"),
        ("include_in_registry_reports", "En reportes"),
    ]
    row_actions = [
        ("Editar", "core:subject_update"),
        ("Eliminar", "core:subject_delete"),
    ]

    def get_queryset(self):
        queryset = (
            Subject.objects.select_related("section", "section__course", "responsible")
            .filter(section__school_year=selected_school_year(self.request))
            .distinct()
        )
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = self.apply_search(queryset, query)
        return queryset

    def apply_search(self, queryset, query):
        return queryset.filter(
            Q(name__icontains=query)
            | Q(section__name__icontains=query)
            | Q(section__course__name__icontains=query)
            | Q(section__school_year__icontains=query)
            | Q(responsible__first_name__icontains=query)
            | Q(responsible__last_name__icontains=query)
        )


class SubjectCreateView(AcademicCreateView):
    model = Subject
    form_class = SubjectForm
    title = "Nueva asignatura"
    success_url = reverse_lazy("core:subject_list")
    cancel_url_name = "core:subject_list"


class SubjectUpdateView(AcademicUpdateView):
    model = Subject
    form_class = SubjectForm
    title = "Editar asignatura"
    success_url = reverse_lazy("core:subject_list")
    cancel_url_name = "core:subject_list"


class SubjectDeleteView(AcademicDeleteView):
    model = Subject
    title = "Eliminar asignatura"
    success_url = reverse_lazy("core:subject_list")
    cancel_url_name = "core:subject_list"
    protected_message = "No se puede eliminar esta asignatura porque tiene calificaciones relacionadas."

    def get_related_summary(self):
        return [
            ("Asignaciones docentes", self.object.teaching_assignments.count()),
            ("Calificaciones", self.object.grades.count()),
            ("Competencias", self.object.subject_competencies.count()),
        ]


class TeachingAssignmentListView(AcademicListView):
    model = TeachingAssignment
    title = "Asignaciones docentes"
    create_url_name = "core:teaching_assignment_create"
    edit_url_name = "core:teaching_assignment_update"
    search_placeholder = "Buscar por seccion, asignatura o docente"
    columns = [
        ("section", "Seccion"),
        ("subject", "Asignatura"),
        ("teacher", "Docente"),
        ("active", "Estado"),
    ]
    row_actions = [
        ("Editar", "core:teaching_assignment_update"),
        ("Eliminar", "core:teaching_assignment_delete"),
    ]

    def get_queryset(self):
        queryset = TeachingAssignment.objects.select_related(
            "section",
            "section__course",
            "subject",
            "subject__section",
            "teacher",
        ).filter(section__school_year=selected_school_year(self.request))
        try:
            teacher_id = int(self.request.GET.get("teacher", ""))
        except (TypeError, ValueError):
            teacher_id = None
        if teacher_id:
            queryset = queryset.filter(teacher_id=teacher_id)
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = self.apply_search(queryset, query)
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        school_year = selected_school_year(self.request)
        context["teacher_filter_options"] = (
            Teacher.objects.filter(
                active=True,
                teaching_assignments__section__school_year=school_year,
            )
            .distinct()
            .order_by("last_name", "first_name")
        )
        try:
            context["selected_teacher_id"] = int(self.request.GET.get("teacher", ""))
        except (TypeError, ValueError):
            context["selected_teacher_id"] = None
        return context

    def apply_search(self, queryset, query):
        return queryset.filter(
            Q(section__name__icontains=query)
            | Q(section__course__name__icontains=query)
            | Q(subject__name__icontains=query)
            | Q(teacher__first_name__icontains=query)
            | Q(teacher__last_name__icontains=query)
        )


class TeachingAssignmentCreateView(AcademicCreateView):
    model = TeachingAssignment
    form_class = TeachingAssignmentForm
    title = "Nueva asignacion docente"
    success_url = reverse_lazy("core:teaching_assignment_list")
    cancel_url_name = "core:teaching_assignment_list"

    def get_initial(self):
        initial = super().get_initial()
        for field_name in ("section", "subject"):
            value = self.request.GET.get(field_name)
            if value:
                initial[field_name] = value
        return initial


class TeachingAssignmentUpdateView(AcademicUpdateView):
    model = TeachingAssignment
    form_class = TeachingAssignmentForm
    title = "Editar asignacion docente"
    success_url = reverse_lazy("core:teaching_assignment_list")
    cancel_url_name = "core:teaching_assignment_list"


class TeachingAssignmentDeleteView(AcademicDeleteView):
    model = TeachingAssignment
    title = "Eliminar asignacion docente"
    success_url = reverse_lazy("core:teaching_assignment_list")
    cancel_url_name = "core:teaching_assignment_list"


class UserAccessListView(ManagementAccessMixin, ListView):
    model = User
    template_name = "core/user_access_list.html"
    paginate_by = 30

    def get_queryset(self):
        queryset = User.objects.select_related(
            "teacher_profile",
            "administrative_employee_profile",
        ).prefetch_related("groups").order_by("username")
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = queryset.filter(
                Q(username__icontains=query)
                | Q(first_name__icontains=query)
                | Q(last_name__icontains=query)
                | Q(email__icontains=query)
            )
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["query"] = self.request.GET.get("q", "").strip()
        first_number = context["page_obj"].start_index() if context.get("is_paginated") else 1
        for order_number, user in enumerate(context["object_list"], start=first_number):
            user.order_number = order_number
        return context


class UserCreateView(ManagementAccessMixin, CreateView):
    model = User
    form_class = UserCreateForm
    template_name = "core/academic_form.html"
    title = "Nuevo usuario"
    success_url = reverse_lazy("core:user_access_list")
    cancel_url_name = "core:user_access_list"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = self.title
        context["cancel_url_name"] = self.cancel_url_name
        return context


class SystemConfigurationView(ManagementAccessMixin, View):
    template_name = "core/system_configuration.html"

    def get(self, request):
        configuration = SystemConfiguration.get_solo()
        return render(
            request,
            self.template_name,
            {"form": SystemConfigurationForm(instance=configuration)},
        )

    def post(self, request):
        configuration = SystemConfiguration.get_solo()
        old_logo_name = configuration.logo.name
        form = SystemConfigurationForm(request.POST, request.FILES, instance=configuration)
        if not form.is_valid():
            return render(request, self.template_name, {"form": form})

        updated_configuration = form.save(commit=False)
        if form.cleaned_data["remove_logo"]:
            updated_configuration.logo = ""
        updated_configuration.save()

        if old_logo_name and old_logo_name != updated_configuration.logo.name:
            configuration._meta.get_field("logo").storage.delete(old_logo_name)

        messages.success(request, "La identidad institucional fue actualizada correctamente.")
        return redirect("core:system_configuration")


class UserAccessUpdateView(ManagementAccessMixin, UpdateView):
    model = User
    form_class = UserAccessForm
    template_name = "core/academic_form.html"
    title = "Editar usuario"
    success_url = reverse_lazy("core:user_access_list")
    cancel_url_name = "core:user_access_list"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = self.title
        context["cancel_url_name"] = self.cancel_url_name
        return context


class UserDeleteView(ManagementAccessMixin, DeleteView):
    model = User
    template_name = "core/confirm_delete.html"
    success_url = reverse_lazy("core:user_access_list")
    cancel_url_name = "core:user_access_list"
    title = "Eliminar usuario"

    def get_queryset(self):
        return super().get_queryset().exclude(pk=self.request.user.pk)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = self.title
        context["cancel_url_name"] = self.cancel_url_name
        return context


class RoleListView(ManagementAccessMixin, ListView):
    model = Group
    template_name = "core/role_list.html"
    paginate_by = 30

    def get_queryset(self):
        queryset = Group.objects.prefetch_related("permissions").order_by("name")
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = queryset.filter(name__icontains=query)
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["query"] = self.request.GET.get("q", "").strip()
        return context


class RoleCreateView(ManagementAccessMixin, CreateView):
    model = Group
    form_class = RoleForm
    template_name = "core/academic_form.html"
    title = "Nuevo rol"
    success_url = reverse_lazy("core:role_list")
    cancel_url_name = "core:role_list"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = self.title
        context["cancel_url_name"] = self.cancel_url_name
        return context


class RoleUpdateView(ManagementAccessMixin, UpdateView):
    model = Group
    form_class = RoleForm
    template_name = "core/academic_form.html"
    title = "Editar rol"
    success_url = reverse_lazy("core:role_list")
    cancel_url_name = "core:role_list"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = self.title
        context["cancel_url_name"] = self.cancel_url_name
        return context


class MySectionsView(AcademicAccessMixin, ListView):
    template_name = "core/my_sections.html"
    paginate_by = 30

    def get_queryset(self):
        assignments = visible_assignments_for_user(self.request.user)
        section_ids = assignments.values_list("section_id", flat=True).distinct()
        return Section.objects.filter(
            pk__in=section_ids,
            school_year=selected_school_year(self.request),
        ).select_related("course", "responsible").order_by(
            "course__name",
            "name",
            "-school_year",
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = "Mis secciones"
        return context


class GradeBookView(AcademicAccessMixin, View):
    template_name = "core/gradebook.html"

    def get_assignment(self, assignment_id):
        return get_object_or_404(
            visible_assignments_for_user(self.request.user).filter(section__school_year=selected_school_year(self.request)),
            pk=assignment_id,
        )

    def get(self, request, assignment_id):
        assignment = self.get_assignment(assignment_id)
        can_edit = can_edit_grades(request.user)
        subject_competencies = get_subject_competencies(assignment.subject)
        rows = self.get_rows(assignment, create_missing=False)
        return render(
            request,
            self.template_name,
            {
                "assignment": assignment,
                "rows": rows,
                "subject_competencies": subject_competencies,
                "period_fields": GRADE_PERIOD_FIELDS,
                "can_edit_grades": can_edit,
            },
        )

    def post(self, request, assignment_id):
        messages.error(request, "La edicion directa en web esta desactivada. Use la plantilla de Excel para actualizar calificaciones.")
        return redirect("core:gradebook", assignment_id=assignment_id)

    def get_rows(self, assignment, create_missing=False):
        enrollments = Enrollment.objects.filter(
            section=assignment.section,
            school_year=assignment.section.school_year,
            active=True,
        ).select_related("student")
        enrollments = sorted(enrollments, key=enrollment_order_key)
        rows = []
        for order_number, enrollment in enumerate(enrollments, start=1):
            competency_cells = []
            for subject_competency in get_subject_competencies(assignment.subject):
                if create_missing:
                    grade, _ = Grade.objects.get_or_create(
                        enrollment=enrollment,
                        subject=assignment.subject,
                        subject_competency=subject_competency,
                    )
                else:
                    grade = Grade.objects.filter(
                        enrollment=enrollment,
                        subject=assignment.subject,
                        subject_competency=subject_competency,
                    ).first()
                competency_values = []
                if grade:
                    competency_values = [value for value in grade.effective_periods if value is not None]
                competency_average = (
                    sum(competency_values) / len(competency_values) if competency_values else None
                )
                competency_cells.append(
                    {
                        "subject_competency": subject_competency,
                        "grade": grade,
                        "average": competency_average,
                    }
                )
            values = []
            period_values = {field_name: [] for field_name in GRADE_PERIOD_FIELDS}
            for competency_cell in competency_cells:
                grade = competency_cell["grade"]
                if grade:
                    for field_name, value in zip(GRADE_PERIOD_FIELDS, grade.effective_periods):
                        if value is not None:
                            values.append(value)
                            period_values[field_name].append(value)
            period_averages = [
                sum(period_values[field_name]) / len(period_values[field_name]) if period_values[field_name] else None
                for field_name in GRADE_PERIOD_FIELDS
            ]
            completed_period_averages = [value for value in period_averages if value is not None]
            average = sum(completed_period_averages) / len(completed_period_averages) if completed_period_averages else None
            completion = GradeCompletion.objects.filter(enrollment=enrollment, subject=assignment.subject).first()
            rows.append(
                {
                    "order_number": order_number,
                    "enrollment": enrollment,
                    "competency_cells": competency_cells,
                    "period_averages": period_averages,
                    "average": average,
                    "completion": completion,
                }
            )
        return rows


GRADE_TEMPLATE_VERSION = "3.0"
GRADE_PERIOD_FIELDS = ("period_1", "period_2", "period_3", "period_4")
GRADE_PERIOD_HEADERS = ("p1", "p2", "p3", "p4")
GRADE_COMPETENCY_FIELDS = (
    "period_1", "recovery_1", "period_2", "recovery_2",
    "period_3", "recovery_3", "period_4", "recovery_4",
)
GRADE_COMPETENCY_HEADERS = ("p1", "rp1", "p2", "rp2", "p3", "rp3", "p4", "rp4")
COMPLETION_FIELDS = (
    "cf",
    "cf_50",
    "cef",
    "cef_50",
    "ccf",
    "ccf_30",
    "ceex",
    "ceex_70",
    "cexf",
    "special_cf",
    "special_ce",
)
COMPLETION_TEXT_FIELDS = ("approved", "reproved")
COMPLETION_LABELS = {
    "cf": "CF",
    "cf_50": "50% CF",
    "cef": "CEF",
    "cef_50": "50% CEF",
    "ccf": "CCF",
    "ccf_30": "30% CCF",
    "ceex": "CEEX",
    "ceex_70": "70% CEEX",
    "cexf": "CEXF",
    "special_cf": "CF Esp.",
    "special_ce": "CE Esp.",
    "approved": "A",
    "reproved": "R",
}
COMPLETION_PREVIEW_FIELDS = ("cf", "cef", "ccf", "ceex", "cexf", "special_cf", "special_ce", "approved", "reproved")
DEFAULT_COMPETENCIES = (
    "Comunicativa",
    "Pensamiento logico, creativo y critico / Resolucion de problemas",
    "Etica y ciudadana / Desarrollo personal y espiritual",
    "Cientifica y tecnologica / Ambiental y de la salud",
)


def parse_grade_value(value):
    if value in (None, ""):
        return None
    try:
        grade_value = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError):
        raise ValueError("La nota debe ser numerica.")
    if grade_value < 0 or grade_value > 100:
        raise ValueError("La nota debe estar entre 0 y 100.")
    return grade_value


def parse_text_value(value):
    if value in (None, ""):
        return ""
    return str(value).strip()[:1].upper()


def normalize_header(value):
    return str(value or "").strip().lower()


def find_grade_header(sheet):
    for row_number in range(1, min(sheet.max_row, 30) + 1):
        values = [normalize_header(cell.value) for cell in sheet[row_number]]
        if "inscripcion_id" in values and all(f"c1_{period}" in values for period in GRADE_PERIOD_HEADERS):
            return row_number, {value: index for index, value in enumerate(values)}
    return None, {}


def read_grade_template_metadata(workbook):
    if "_referencia" not in workbook.sheetnames:
        return {}
    sheet = workbook["_referencia"]
    metadata = {}
    for key, value in sheet.iter_rows(min_row=1, max_col=2, values_only=True):
        if key:
            metadata[str(key)] = value
    return metadata


def get_subject_competencies(subject):
    subject_competencies = []
    for description in DEFAULT_COMPETENCIES:
        competency, _ = Competency.objects.get_or_create(description=description)
        subject_competency, _ = SubjectCompetency.objects.get_or_create(subject=subject, competency=competency)
        subject_competencies.append(subject_competency)
    return subject_competencies


class GradeImportView(AcademicAccessMixin, View):
    template_name = "core/grade_import.html"
    session_key = "grade_import_preview"

    def dispatch(self, request, *args, **kwargs):
        if not can_import_grades(request.user):
            messages.error(request, "No tienes permiso para importar calificaciones.")
            return redirect("core:grade_stats")
        return super().dispatch(request, *args, **kwargs)

    def get_assignments(self):
        return visible_assignments_for_user(self.request.user).filter(section__school_year=selected_school_year(self.request)).order_by(
            "section__course__name",
            "section__name",
            "subject__name",
        )

    def get_selected_assignment(self, assignment_id):
        if not assignment_id:
            return None
        return self.get_assignments().filter(pk=assignment_id).first()

    def prepare_form(self, form, selected_assignment=None):
        if selected_assignment:
            form.fields["teaching_assignment"].widget = forms.HiddenInput()
            form.fields["teaching_assignment"].initial = selected_assignment.pk
        return form

    def render_page(self, request, form, preview=None, result=None, selected_assignment=None):
        form = self.prepare_form(form, selected_assignment)
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "preview": preview,
                "result": result,
                "selected_assignment": selected_assignment,
            },
        )

    def get(self, request):
        selected_assignment = self.get_selected_assignment(request.GET.get("assignment"))
        initial = {"teaching_assignment": selected_assignment.pk} if selected_assignment else {}
        form = GradeImportForm(assignments=self.get_assignments(), initial=initial)
        request.session.pop(self.session_key, None)
        return self.render_page(request, form, selected_assignment=selected_assignment)

    def post(self, request):
        action = request.POST.get("action", "preview")
        selected_assignment = self.get_selected_assignment(request.POST.get("teaching_assignment"))
        if action == "cancel":
            request.session.pop(self.session_key, None)
            initial = {"teaching_assignment": selected_assignment.pk} if selected_assignment else {}
            form = GradeImportForm(assignments=self.get_assignments(), initial=initial)
            return self.render_page(request, form, selected_assignment=selected_assignment)

        if action == "confirm":
            saved_preview = request.session.get(self.session_key)
            preview_assignment = self.get_selected_assignment(saved_preview.get("assignment_id")) if saved_preview else selected_assignment
            initial = {"teaching_assignment": preview_assignment.pk} if preview_assignment else {}
            form = GradeImportForm(assignments=self.get_assignments(), initial=initial)
            if not saved_preview:
                form.add_error(None, "No hay una vista previa pendiente. Selecciona el archivo nuevamente.")
                return self.render_page(request, form, selected_assignment=preview_assignment)
            assignment = get_object_or_404(self.get_assignments(), pk=saved_preview["assignment_id"])
            result = self.commit_preview(assignment, saved_preview["rows"])
            request.session.pop(self.session_key, None)
            return self.render_page(request, form, result=result, selected_assignment=assignment)

        form = GradeImportForm(request.POST, request.FILES, assignments=self.get_assignments())
        if not form.is_valid():
            return self.render_page(request, form, selected_assignment=selected_assignment)

        assignment = form.cleaned_data["teaching_assignment"]
        try:
            preview = self.build_preview(assignment, form.cleaned_data["excel_file"])
        except (BadZipFile, EOFError, InvalidFileException, ParseError):
            form.add_error(
                "excel_file",
                "No se pudo leer el archivo. Sube una plantilla Excel .xlsx válida descargada de esta asignatura.",
            )
            return self.render_page(request, form, selected_assignment=assignment)
        if preview["rows"]:
            request.session[self.session_key] = {
                "assignment_id": assignment.pk,
                "rows": preview["rows"],
            }
            request.session.modified = True
        return self.render_page(request, form, preview=preview, selected_assignment=assignment)

    def clean_decimal_for_session(self, value):
        return str(value) if value is not None else None

    def format_preview_value(self, value):
        return "" if value in (None, "") else str(value)

    def build_completion_summary(self, completion):
        summary = []
        for field_name in COMPLETION_PREVIEW_FIELDS:
            value = self.format_preview_value(completion.get(field_name))
            if value:
                summary.append({"label": COMPLETION_LABELS[field_name], "value": value})
        return summary

    def build_preview(self, assignment, excel_file):
        workbook = load_workbook(excel_file, data_only=True)
        metadata = read_grade_template_metadata(workbook)
        template_assignment_id = metadata.get("assignment_id")
        if template_assignment_id:
            try:
                template_assignment_id = int(template_assignment_id)
            except (TypeError, ValueError):
                template_assignment_id = None
        if template_assignment_id and template_assignment_id != assignment.pk:
            return {
                "rows": [],
                "total": 0,
                "valid": 0,
                "skipped": 0,
                "errors": ["La plantilla cargada no corresponde a la seccion/asignatura seleccionada."],
            }

        sheet = workbook["Calificaciones"] if "Calificaciones" in workbook.sheetnames else workbook.active
        header_row, header_map = find_grade_header(sheet)
        if not header_row:
            return {
                "rows": [],
                "total": 0,
                "valid": 0,
                "skipped": 0,
                "errors": ["No se encontro un encabezado valido de calificaciones en el archivo."],
            }

        enrollment_index = header_map["inscripcion_id"]
        subject_competencies = get_subject_competencies(assignment.subject)
        required_columns = [
            f"c{competency_index}_{header}"
            for competency_index in range(1, len(subject_competencies) + 1)
            for header in GRADE_PERIOD_HEADERS
        ]
        missing_columns = [column for column in required_columns if column not in header_map]
        if missing_columns:
            return {
                "rows": [],
                "total": 0,
                "valid": 0,
                "skipped": 0,
                "errors": ["La plantilla no contiene todas las columnas de competencias requeridas."],
            }
        preview_rows = []
        skipped = 0
        errors = []
        for row_number, row in enumerate(sheet.iter_rows(min_row=header_row + 1, values_only=True), start=header_row + 1):
            enrollment_id = row[enrollment_index] if len(row) > enrollment_index else None
            if not enrollment_id:
                skipped += 1
                continue
            try:
                enrollment = Enrollment.objects.select_related("student").get(
                    pk=enrollment_id,
                    section=assignment.section,
                    school_year=assignment.section.school_year,
                    active=True,
                )
            except Enrollment.DoesNotExist:
                skipped += 1
                errors.append(f"Fila {row_number}: estudiante no pertenece a esta seccion.")
                continue
            try:
                competencies = []
                for competency_index, subject_competency in enumerate(subject_competencies, start=1):
                    values = {}
                    for field_name, header in zip(GRADE_COMPETENCY_FIELDS, GRADE_COMPETENCY_HEADERS):
                        column_index = header_map.get(f"c{competency_index}_{header}")
                        raw_value = row[column_index] if column_index is not None and len(row) > column_index else None
                        values[field_name] = self.clean_decimal_for_session(parse_grade_value(raw_value))
                    competencies.append(
                        {
                            "subject_competency_id": subject_competency.pk,
                            "label": f"Competencia {competency_index}",
                            "values": values,
                        }
                    )
                completion = {}
                completion_columns = [
                    column for column in (*COMPLETION_FIELDS, *COMPLETION_TEXT_FIELDS) if column in header_map
                ]
                if completion_columns:
                    for field_name in COMPLETION_FIELDS:
                        if field_name in header_map:
                            column_index = header_map[field_name]
                            raw_value = row[column_index] if len(row) > column_index else None
                            completion[field_name] = self.clean_decimal_for_session(parse_grade_value(raw_value))
                    for field_name in COMPLETION_TEXT_FIELDS:
                        if field_name in header_map:
                            column_index = header_map[field_name]
                            raw_value = row[column_index] if len(row) > column_index else None
                            completion[field_name] = parse_text_value(raw_value)
                completion_summary = self.build_completion_summary(completion)
            except ValueError as exc:
                skipped += 1
                errors.append(f"Fila {row_number}: {exc}")
                continue
            preview_rows.append(
                {
                    "row_number": row_number,
                    "enrollment_id": enrollment.pk,
                    "student": str(enrollment.student),
                    "competencies": competencies,
                    "completion": completion,
                    "completion_summary": completion_summary,
                }
            )

        return {
            "rows": preview_rows,
            "total": len(preview_rows) + skipped,
            "valid": len(preview_rows),
            "skipped": skipped,
            "errors": errors[:10],
        }

    def commit_preview(self, assignment, rows):
        updated = 0
        completion_updated = 0
        skipped = 0
        errors = []
        for row in rows:
            try:
                enrollment = Enrollment.objects.get(
                    pk=row["enrollment_id"],
                    section=assignment.section,
                    school_year=assignment.section.school_year,
                    active=True,
                )
            except Enrollment.DoesNotExist:
                skipped += 1
                continue
            try:
                for competency_row in row["competencies"]:
                    subject_competency = SubjectCompetency.objects.get(
                        pk=competency_row["subject_competency_id"],
                        subject=assignment.subject,
                    )
                    grade, _ = Grade.objects.get_or_create(
                        enrollment=enrollment,
                        subject=assignment.subject,
                        subject_competency=subject_competency,
                    )
                    for field_name in GRADE_COMPETENCY_FIELDS:
                        setattr(grade, field_name, parse_grade_value(competency_row["values"].get(field_name)))
                    grade.save()

                if row.get("completion"):
                    completion, _ = GradeCompletion.objects.get_or_create(
                        enrollment=enrollment,
                        subject=assignment.subject,
                    )
                    for field_name in COMPLETION_FIELDS:
                        setattr(completion, field_name, parse_grade_value(row["completion"].get(field_name)))
                    for field_name in COMPLETION_TEXT_FIELDS:
                        setattr(completion, field_name, parse_text_value(row["completion"].get(field_name)))
                    completion.save()
                    if row.get("completion_summary"):
                        completion_updated += 1
            except (ValueError, SubjectCompetency.DoesNotExist) as exc:
                skipped += 1
                errors.append(f"{row.get('student', 'Fila desconocida')}: {exc}")
                continue
            updated += 1
        return {"updated": updated, "completion_updated": completion_updated, "skipped": skipped, "errors": errors[:10]}


class GradeTemplateDownloadView(AcademicAccessMixin, View):
    def get(self, request, assignment_id):
        assignment = get_object_or_404(
            visible_assignments_for_user(request.user).filter(section__school_year=selected_school_year(request)),
            pk=assignment_id,
        )
        subject_competencies = get_subject_competencies(assignment.subject)
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Calificaciones"

        title_fill = PatternFill("solid", fgColor="1F4E78")
        section_fill = PatternFill("solid", fgColor="D9EAF7")
        header_fill = PatternFill("solid", fgColor="305496")
        locked_fill = PatternFill("solid", fgColor="F3F6FA")
        editable_fill = PatternFill("solid", fgColor="FFF2CC")
        border_color = "D9E2F3"
        thin_border = Border(
            left=Side(style="thin", color=border_color),
            right=Side(style="thin", color=border_color),
            top=Side(style="thin", color=border_color),
            bottom=Side(style="thin", color=border_color),
        )

        identity_columns = 4
        columns_per_competency = len(GRADE_COMPETENCY_HEADERS)
        first_grade_column = identity_columns + 1
        last_grade_column = identity_columns + len(subject_competencies) * columns_per_competency
        first_period_average_column = last_grade_column + 1
        last_period_average_column = first_period_average_column + len(GRADE_PERIOD_HEADERS) - 1
        average_column = last_period_average_column + 1
        status_column = average_column + 1
        first_completion_column = status_column + 1
        completion_column_count = len(COMPLETION_FIELDS) + len(COMPLETION_TEXT_FIELDS)
        last_completion_column = first_completion_column + completion_column_count - 1
        last_column_letter = get_column_letter(last_completion_column)

        sheet.merge_cells(f"A1:{last_column_letter}1")
        sheet["A1"] = "PLANTILLA DE CALIFICACIONES - UNA ASIGNATURA"
        sheet["A1"].fill = title_fill
        sheet["A1"].font = Font(color="FFFFFF", bold=True, size=14)
        sheet["A1"].alignment = Alignment(horizontal="center")

        metadata_rows = [
            ("Curso", str(assignment.section.course), "Seccion", assignment.section.name),
            ("Asignatura", assignment.subject.name, "Docente", str(assignment.teacher)),
            ("Ano escolar", assignment.section.school_year or "", "Fecha de descarga", request.user.get_username()),
        ]
        for row_number, row_values in enumerate(metadata_rows, start=3):
            sheet.append([])
            sheet[f"A{row_number}"], sheet[f"B{row_number}"], sheet[f"D{row_number}"], sheet[f"E{row_number}"] = row_values
            for cell in (sheet[f"A{row_number}"], sheet[f"D{row_number}"]):
                cell.fill = section_fill
                cell.font = Font(bold=True)
            for cell in sheet[row_number]:
                cell.alignment = Alignment(vertical="center")

        sheet.merge_cells(f"A7:{last_column_letter}7")
        sheet["A7"] = "Cada periodo P1, P2, P3 y P4 tiene una recuperacion opcional RP1, RP2, RP3 y RP4. El sistema cargara todas las notas colocadas; cuando exista una recuperacion para una P menor de 70, ese valor la sustituira en el promedio. Use valores de 0 a 100. No elimine filas ni cambie los encabezados."
        sheet["A7"].fill = PatternFill("solid", fgColor="E2F0D9")
        sheet["A7"].font = Font(color="375623", bold=True)
        sheet["A7"].alignment = Alignment(wrap_text=True)

        group_header_row = 9
        header_row = 10
        technical_header_row = 11
        identity_headers = [
            "inscripcion_id",
            "No.",
            "Apellido(s)",
            "Nombre(s)",
        ]
        visible_headers = identity_headers[:]
        technical_headers = identity_headers[:]
        for index, subject_competency in enumerate(subject_competencies, start=1):
            visible_headers.extend(["P1", "RP1", "P2", "RP2", "P3", "RP3", "P4", "RP4"])
            technical_headers.extend([f"c{index}_{header}" for header in GRADE_COMPETENCY_HEADERS])
        visible_headers.extend(["PC1", "PC2", "PC3", "PC4"])
        technical_headers.extend(["pc1", "pc2", "pc3", "pc4"])
        visible_headers.extend(["Promedio", "Estado"])
        technical_headers.extend(["promedio", "estado"])
        visible_headers.extend(["CF", "50% CF", "CEF", "50% CEF", "CCF", "30% CCF", "CEEX", "70% CEEX", "CEXF", "CF Esp.", "CE Esp.", "A", "R"])
        technical_headers.extend([*COMPLETION_FIELDS, *COMPLETION_TEXT_FIELDS])

        for column_number, value in enumerate(visible_headers, start=1):
            sheet.cell(row=header_row, column=column_number).value = value
        for column_number, value in enumerate(technical_headers, start=1):
            sheet.cell(row=technical_header_row, column=column_number).value = value
        sheet.row_dimensions[technical_header_row].hidden = True

        for column_number, header in enumerate(identity_headers, start=1):
            cell = sheet.cell(row=group_header_row, column=column_number)
            cell.value = header
            cell.fill = header_fill
            cell.font = Font(color="FFFFFF", bold=True)
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = thin_border
            sheet.merge_cells(start_row=group_header_row, start_column=column_number, end_row=header_row, end_column=column_number)

        for competency_index, subject_competency in enumerate(subject_competencies, start=1):
            start_column = first_grade_column + (competency_index - 1) * columns_per_competency
            end_column = start_column + columns_per_competency - 1
            sheet.merge_cells(
                start_row=group_header_row,
                start_column=start_column,
                end_row=group_header_row,
                end_column=end_column,
            )
            cell = sheet.cell(row=group_header_row, column=start_column)
            cell.value = f"Competencia {competency_index}: {subject_competency.competency.description}"
            cell.fill = header_fill
            cell.font = Font(color="FFFFFF", bold=True)
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = thin_border

        sheet.merge_cells(
            start_row=group_header_row,
            start_column=first_period_average_column,
            end_row=group_header_row,
            end_column=last_period_average_column,
        )
        cell = sheet.cell(row=group_header_row, column=first_period_average_column)
        cell.value = "Promedio por periodo"
        cell.fill = header_fill
        cell.font = Font(color="FFFFFF", bold=True)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = thin_border

        for column_number, header in ((average_column, "Promedio"), (status_column, "Estado")):
            cell = sheet.cell(row=group_header_row, column=column_number)
            cell.value = header
            cell.fill = header_fill
            cell.font = Font(color="FFFFFF", bold=True)
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = thin_border
            sheet.merge_cells(start_row=group_header_row, start_column=column_number, end_row=header_row, end_column=column_number)

        sheet.merge_cells(
            start_row=group_header_row,
            start_column=first_completion_column,
            end_row=group_header_row,
            end_column=last_completion_column,
        )
        cell = sheet.cell(row=group_header_row, column=first_completion_column)
        cell.value = "Evaluacion completiva"
        cell.fill = header_fill
        cell.font = Font(color="FFFFFF", bold=True)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = thin_border

        for cell in sheet[header_row]:
            if cell.value:
                cell.fill = header_fill
                cell.font = Font(color="FFFFFF", bold=True)
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = thin_border
        for cell in sheet[technical_header_row]:
            cell.fill = header_fill
            cell.font = Font(color="FFFFFF", bold=True)
            cell.border = thin_border

        enrollments = Enrollment.objects.filter(
            section=assignment.section,
            school_year=assignment.section.school_year,
            active=True,
        ).select_related("student")
        enrollments = sorted(enrollments, key=enrollment_order_key)
        first_data_row = technical_header_row + 1
        for order_number, enrollment in enumerate(enrollments, start=1):
            row_number = first_data_row + order_number - 1
            grades_by_competency = {
                grade.subject_competency_id: grade
                for grade in Grade.objects.filter(enrollment=enrollment, subject=assignment.subject)
            }
            row_values = [
                enrollment.pk,
                order_number,
                enrollment.student.last_name,
                enrollment.student.first_name,
            ]
            for subject_competency in subject_competencies:
                grade = grades_by_competency.get(subject_competency.pk)
                row_values.extend(
                    [
                        grade.period_1 if grade else "",
                        grade.recovery_1 if grade else "",
                        grade.period_2 if grade else "",
                        grade.recovery_2 if grade else "",
                        grade.period_3 if grade else "",
                        grade.recovery_3 if grade else "",
                        grade.period_4 if grade else "",
                        grade.recovery_4 if grade else "",
                    ]
                )

            def effective_period_formula(competency_index, period_index):
                start = first_grade_column + competency_index * columns_per_competency
                target_offset = period_index * 2
                recovery_offset = target_offset + 1
                target = f"{get_column_letter(start + target_offset)}{row_number}"
                recovery = f"{get_column_letter(start + recovery_offset)}{row_number}"
                return f"IF(AND(ISNUMBER({target}),{target}<70,ISNUMBER({recovery})),{recovery},{target})"

            period_average_formulas = []
            for period_index in range(len(GRADE_PERIOD_HEADERS)):
                period_cells = [
                    effective_period_formula(competency_index, period_index)
                    for competency_index in range(len(subject_competencies))
                ]
                period_range = ",".join(period_cells)
                period_average_formulas.append(f'=IF(COUNT({period_range})=0,"",ROUND(AVERAGE({period_range}),2))')
            row_values.extend(period_average_formulas)
            row_values.extend(
                [
                    f'=IF(COUNT({get_column_letter(first_period_average_column)}{row_number}:{get_column_letter(last_period_average_column)}{row_number})=0,"",ROUND(AVERAGE({get_column_letter(first_period_average_column)}{row_number}:{get_column_letter(last_period_average_column)}{row_number}),0))',
                    f'=IF(COUNT({",".join(f"{get_column_letter(first_grade_column + competency_index * columns_per_competency + offset)}{row_number}" for competency_index in range(len(subject_competencies)) for offset in (0, 2, 4, 6))})=0,"Pendiente",IF(COUNT({",".join(f"{get_column_letter(first_grade_column + competency_index * columns_per_competency + offset)}{row_number}" for competency_index in range(len(subject_competencies)) for offset in (0, 2, 4, 6))})={len(subject_competencies) * len(GRADE_PERIOD_HEADERS)},"Completo","Parcial"))',
                ]
            )
            completion = GradeCompletion.objects.filter(enrollment=enrollment, subject=assignment.subject).first()
            cf_col = get_column_letter(first_completion_column)
            cf50_col = get_column_letter(first_completion_column + 1)
            cef_col = get_column_letter(first_completion_column + 2)
            cef50_col = get_column_letter(first_completion_column + 3)
            ccf_col = get_column_letter(first_completion_column + 4)
            ccf30_col = get_column_letter(first_completion_column + 5)
            ceex_col = get_column_letter(first_completion_column + 6)
            ceex70_col = get_column_letter(first_completion_column + 7)
            cexf_col = get_column_letter(first_completion_column + 8)
            special_cf_col = get_column_letter(first_completion_column + 9)
            special_ce_col = get_column_letter(first_completion_column + 10)
            existing_cef = completion.cef if completion else ""
            existing_ceex = completion.ceex if completion else ""
            existing_special_cf = completion.special_cf if completion else ""
            existing_special_ce = completion.special_ce if completion else ""
            row_values.extend(
                [
                    f'=IF({get_column_letter(average_column)}{row_number}="","",ROUND({get_column_letter(average_column)}{row_number},0))',
                    f'=IF({cf_col}{row_number}="","",ROUND({cf_col}{row_number}*0.5,0))',
                    existing_cef,
                    f'=IF({cef_col}{row_number}="","",ROUND({cef_col}{row_number}*0.5,0))',
                    f'=IF({cef_col}{row_number}="","",ROUND(SUM({cf50_col}{row_number},{cef50_col}{row_number}),0))',
                    f'=IF({ccf_col}{row_number}="","",ROUND({ccf_col}{row_number}*0.3,0))',
                    existing_ceex,
                    f'=IF({ceex_col}{row_number}="","",ROUND({ceex_col}{row_number}*0.7,0))',
                    f'=IF({ceex_col}{row_number}="","",ROUND(SUM({ccf30_col}{row_number},{ceex70_col}{row_number}),0))',
                    existing_special_cf,
                    existing_special_ce,
                    f'=IF(MAX({cf_col}{row_number},{ccf_col}{row_number},{cexf_col}{row_number},{special_cf_col}{row_number},{special_ce_col}{row_number})>=70,"A","")',
                    f'=IF(COUNT({cf_col}{row_number},{ccf_col}{row_number},{cexf_col}{row_number},{special_cf_col}{row_number},{special_ce_col}{row_number})=0,"",IF(MAX({cf_col}{row_number},{ccf_col}{row_number},{cexf_col}{row_number},{special_cf_col}{row_number},{special_ce_col}{row_number})>=70,"","R"))',
                ]
            )
            sheet.append(row_values)

        last_data_row = max(sheet.max_row, first_data_row)
        sheet.column_dimensions["A"].hidden = True
        for column_number in range(1, last_completion_column + 1):
            column_letter = get_column_letter(column_number)
            if column_number == 2:
                sheet.column_dimensions[column_letter].width = 8
            elif column_number in (3, 4):
                sheet.column_dimensions[column_letter].width = 26
            elif column_number == status_column:
                sheet.column_dimensions[column_letter].width = 16
            elif first_completion_column <= column_number <= last_completion_column:
                sheet.column_dimensions[column_letter].width = 11
            elif first_grade_column <= column_number <= average_column:
                sheet.column_dimensions[column_letter].width = 10
        sheet.row_dimensions[1].height = 28
        sheet.row_dimensions[7].height = 34
        sheet.row_dimensions[group_header_row].height = 44
        sheet.freeze_panes = f"{get_column_letter(first_grade_column)}{first_data_row}"
        sheet.auto_filter.ref = f"B{header_row}:{last_column_letter}{last_data_row}"

        for row in sheet.iter_rows(min_row=first_data_row, max_row=last_data_row, min_col=1, max_col=last_completion_column):
            for cell in row:
                cell.border = thin_border
                cell.alignment = Alignment(vertical="center", wrap_text=True)
                cell.protection = Protection(locked=True)
                if first_grade_column <= cell.column <= last_grade_column:
                    cell.fill = editable_fill
                    cell.protection = Protection(locked=False)
                    cell.number_format = "0"
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                elif cell.column == average_column:
                    cell.number_format = "0"
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                    cell.fill = locked_fill
                elif first_period_average_column <= cell.column <= last_period_average_column:
                    cell.number_format = "0.00"
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                    cell.fill = locked_fill
                elif cell.column in {2, status_column}:
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                    cell.fill = locked_fill
                elif first_completion_column <= cell.column <= last_completion_column:
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                    cell.fill = locked_fill
                    if cell.column in {first_completion_column + 11, first_completion_column + 12}:
                        cell.number_format = "@"
                    else:
                        cell.number_format = "0"
                    if cell.column in {first_completion_column + 2, first_completion_column + 6, first_completion_column + 9, first_completion_column + 10}:
                        cell.fill = editable_fill
                        cell.protection = Protection(locked=False)

        validation = DataValidation(
            type="decimal",
            operator="between",
            formula1="0",
            formula2="100",
            allow_blank=True,
        )
        validation.error = "La calificacion debe estar entre 0 y 100."
        validation.errorTitle = "Calificacion invalida"
        validation.prompt = "Digite una calificacion de 0 a 100."
        validation.promptTitle = "Calificacion"
        sheet.add_data_validation(validation)
        validation.add(f"{get_column_letter(first_grade_column)}{first_data_row}:{get_column_letter(last_grade_column)}{last_data_row}")
        validation.add(f"{get_column_letter(first_completion_column + 2)}{first_data_row}:{get_column_letter(first_completion_column + 2)}{last_data_row}")
        validation.add(f"{get_column_letter(first_completion_column + 6)}{first_data_row}:{get_column_letter(first_completion_column + 6)}{last_data_row}")
        validation.add(f"{get_column_letter(first_completion_column + 9)}{first_data_row}:{get_column_letter(first_completion_column + 10)}{last_data_row}")

        for column_number in range(first_grade_column, last_grade_column + 1):
            sheet.cell(row=header_row, column=column_number).comment = Comment(
                "Campo editable por el docente. Valores permitidos: 0 a 100.",
                "SchoolAdmin",
            )
        completion_comments = {
            first_completion_column + 2: "Ingrese CEF cuando el estudiante aplique para evaluacion completiva.",
            first_completion_column + 6: "Ingrese CEEX cuando el estudiante aplique para evaluacion extraordinaria.",
            first_completion_column + 9: "Ingrese CF Esp. si corresponde.",
            first_completion_column + 10: "Ingrese CE Esp. si corresponde.",
        }
        for column_number, comment_text in completion_comments.items():
            sheet.cell(row=header_row, column=column_number).comment = Comment(comment_text, "SchoolAdmin")

        reference = workbook.create_sheet("_referencia")
        reference.sheet_state = "hidden"
        reference.append(["format_version", GRADE_TEMPLATE_VERSION])
        reference.append(["assignment_id", assignment.pk])
        reference.append(["section_id", assignment.section_id])
        reference.append(["subject_id", assignment.subject_id])
        reference.append(["course", str(assignment.section.course)])
        reference.append(["section", assignment.section.name])
        reference.append(["subject", assignment.subject.name])
        reference.append(["teacher", str(assignment.teacher)])
        for index, subject_competency in enumerate(subject_competencies, start=1):
            reference.append([f"competency_{index}_id", subject_competency.pk])
            reference.append([f"competency_{index}", subject_competency.competency.description])

        response = HttpResponse(
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        filename = f"calificaciones_{assignment.section}_{assignment.subject.name}.xlsx".replace(" ", "_")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        workbook.save(response)
        return response


class GradeStatsView(AcademicAccessMixin, View):
    template_name = "core/grade_stats.html"

    def dispatch(self, request, *args, **kwargs):
        if not can_view_grade_stats(request.user):
            messages.error(request, "No tienes permiso para ver estadisticas de calificaciones.")
            return redirect("core:dashboard")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request):
        grades = visible_grades_for_user(request.user).filter(enrollment__school_year=selected_school_year(request))
        context = {
            "grade_count": grades.count(),
            "period_1_avg": grades.aggregate(value=Avg("period_1"))["value"],
            "period_2_avg": grades.aggregate(value=Avg("period_2"))["value"],
            "period_3_avg": grades.aggregate(value=Avg("period_3"))["value"],
            "period_4_avg": grades.aggregate(value=Avg("period_4"))["value"],
            "by_course": grades.values("enrollment__course__name").annotate(total=Count("id"), p1=Avg("period_1")).order_by(
                "enrollment__course__name"
            ),
            "by_section": grades.values("subject__section__course__name", "subject__section__name").annotate(
                total=Count("id"),
                p1=Avg("period_1"),
            ).order_by("subject__section__course__name", "subject__section__name"),
            "by_subject": sorted(
                grades.values("subject__name")
                .annotate(total=Count("id"), p1=Avg("period_1")),
                key=lambda row: report_subject_order_key(row["subject__name"]),
            ),
            "by_student": grades.values(
                "enrollment__student__first_name",
                "enrollment__student__last_name",
                "enrollment__student__document_id",
            ).annotate(total=Count("id"), p1=Avg("period_1")).order_by(
                "enrollment__student__last_name",
                "enrollment__student__first_name",
            )[:50],
        }
        context.update(school_year_context(request))
        return render(request, self.template_name, context)


class RegistryReportView(AcademicAccessMixin, View):
    template_name = "core/registry_report_form.html"

    def dispatch(self, request, *args, **kwargs):
        if not (can_view_all_academic(request.user) or can_manage_registry_reports(request.user) or is_teacher_user(request.user)):
            messages.error(request, "No tienes permiso para acceder a reportes de registro.")
            return redirect("core:dashboard")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request):
        report_configuration = None
        selected_section = None
        section_id = request.GET.get("section")
        if section_id:
            selected_section = Section.objects.filter(
                pk=section_id,
                school_year=selected_school_year(request),
                active=True,
            ).select_related("course").first()
        initial = {}
        if request.GET.get("report_type"):
            initial["report_type"] = request.GET["report_type"]
        if request.GET.get("scope"):
            initial["scope"] = request.GET["scope"]
        if selected_section:
            report_configuration = RegistryReportConfiguration.objects.filter(
                course=selected_section.course,
                school_year=selected_section.school_year,
            ).first()
            initial["section"] = selected_section
            if report_configuration:
                initial["center_name"] = report_configuration.center_name
                initial["annual_phrase"] = report_configuration.annual_phrase
        form = RegistryReportForm(school_year=selected_school_year(request), initial=initial)
        context = {
            "form": form,
            "title": "Reportes de registro",
            "report_configuration": report_configuration,
            "system_configuration": SystemConfiguration.get_solo(),
            "selected_section": selected_section,
        }
        context.update(school_year_context(request))
        return render(request, self.template_name, context)

    def post(self, request):
        form = RegistryReportForm(request.POST, request.FILES, school_year=selected_school_year(request))
        if not form.is_valid():
            context = {
                "form": form,
                "title": "Reportes de registro",
                "system_configuration": SystemConfiguration.get_solo(),
                "selected_section": form.cleaned_data.get("section"),
            }
            context.update(school_year_context(request))
            return render(request, self.template_name, context)

        section = form.cleaned_data["section"]
        report_type = form.cleaned_data["report_type"]
        scope = form.cleaned_data["scope"]
        student = form.cleaned_data.get("student")
        if not section.subjects.exists() and request.POST.get("action") != "save_configuration":
            form.add_error("section", "Esta seccion no tiene materias registradas para el ano escolar seleccionado.")
            context = {
                "form": form,
                "title": "Reportes de registro",
                "system_configuration": SystemConfiguration.get_solo(),
            }
            context.update(school_year_context(request))
            return render(request, self.template_name, context)
        report_configuration, _ = RegistryReportConfiguration.objects.get_or_create(
            course=section.course,
            school_year=section.school_year,
        )
        annual_phrase = form.cleaned_data.get("annual_phrase", "").strip()
        report_configuration.center_name = form.cleaned_data.get("center_name", "").strip()
        if annual_phrase:
            report_configuration.annual_phrase = annual_phrase
        if form.cleaned_data.get("remove_report_logo"):
            report_configuration.logo = ""
        elif form.cleaned_data.get("report_logo"):
            report_configuration.logo = form.cleaned_data["report_logo"]
        if form.cleaned_data.get("remove_teacher_signature"):
            section.teacher_signature = ""
        elif form.cleaned_data.get("teacher_signature"):
            section.teacher_signature = form.cleaned_data["teacher_signature"]
        if form.cleaned_data.get("remove_teacher_signature") or form.cleaned_data.get("teacher_signature"):
            section.save(update_fields=["teacher_signature", "updated_at"])
        if form.cleaned_data.get("remove_director_signature"):
            report_configuration.director_signature = ""
        elif form.cleaned_data.get("director_signature"):
            report_configuration.director_signature = form.cleaned_data["director_signature"]
        system_configuration = SystemConfiguration.get_solo()
        if form.cleaned_data.get("remove_center_seal"):
            system_configuration.center_seal = ""
            system_configuration.save()
        elif form.cleaned_data.get("center_seal"):
            system_configuration.center_seal = form.cleaned_data["center_seal"]
            system_configuration.save()
        report_configuration.save()
        if request.POST.get("action") == "save_configuration":
            messages.success(request, f"La personalizacion de {section.course} se guardo correctamente.")
            return redirect(f"{reverse('core:registry_reports')}?section={section.pk}")
        enrollments = (
            Enrollment.objects.filter(
                section=section,
                school_year=section.school_year,
                active=True,
            )
            .select_related("student", "course", "section")
        )
        if scope == RegistryReportForm.SCOPE_STUDENT:
            enrollments = enrollments.filter(student=student)
        enrollments = sorted(enrollments, key=enrollment_order_key)

        if report_type == RegistryReportForm.REPORT_FINAL_ACT:
            content = build_final_act_pdf(section, report_configuration=report_configuration)
            filename = f"acta_final_{section.course.name}_{section.name}.pdf"
        elif report_type == RegistryReportForm.REPORT_RCF:
            enrollment_list = list(enrollments)
            if not enrollment_list:
                form.add_error(None, "No se encontraron estudiantes inscritos para generar el RCF.")
                context = {
                    "form": form,
                    "title": "Reportes de registro",
                    "system_configuration": SystemConfiguration.get_solo(),
                }
                context.update(school_year_context(request))
                return render(request, self.template_name, context)
            content = build_rcf_reports_pdf(enrollment_list, section, report_configuration=report_configuration)
            if scope == RegistryReportForm.SCOPE_STUDENT:
                enrollment = enrollment_list[0]
                filename = f"rcf_{enrollment.student.last_name}_{enrollment.student.first_name}.pdf"
            else:
                filename = f"rcf_colectivo_{section.course.name}_{section.name}.pdf"
        else:
            enrollment_list = list(enrollments)
            if not enrollment_list:
                form.add_error(None, "No hay estudiantes inscritos en esa seleccion.")
                context = {
                    "form": form,
                    "title": "Reportes de registro",
                    "system_configuration": SystemConfiguration.get_solo(),
                }
                context.update(school_year_context(request))
                return render(request, self.template_name, context)
            content = build_periodic_report_pdf(section, enrollment_list, report_configuration=report_configuration)
            suffix = "individual" if scope == RegistryReportForm.SCOPE_STUDENT else "colectivo"
            filename = f"boletin_periodo_{section.course.name}_{section.name}_{suffix}.pdf"

        response = HttpResponse(content, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{filename.replace(" ", "_")}"'
        return response


class EquipmentCategoryListView(AdministrationListView):
    model = EquipmentCategory
    title = "Categorias de equipos"
    create_url_name = "core:equipment_category_create"
    edit_url_name = "core:equipment_category_update"
    search_placeholder = "Buscar categoria"
    columns = [("name", "Categoria"), ("active", "Estado")]

    def apply_search(self, queryset, query):
        return queryset.filter(Q(name__icontains=query) | Q(description__icontains=query))


class EquipmentCategoryCreateView(AdministrationCreateView):
    model = EquipmentCategory
    form_class = EquipmentCategoryForm
    title = "Nueva categoria de equipo"
    success_url = reverse_lazy("core:equipment_category_list")
    cancel_url_name = "core:equipment_category_list"


class EquipmentCategoryUpdateView(AdministrationUpdateView):
    model = EquipmentCategory
    form_class = EquipmentCategoryForm
    title = "Editar categoria de equipo"
    success_url = reverse_lazy("core:equipment_category_list")
    cancel_url_name = "core:equipment_category_list"


class EquipmentItemListView(AdministrationListView):
    model = EquipmentItem
    title = "Inventario de equipos"
    create_url_name = "core:equipment_item_create"
    edit_url_name = "core:equipment_item_update"
    search_placeholder = "Buscar por codigo, equipo, marca o ubicacion"
    columns = [
        ("code", "Codigo"),
        ("name", "Equipo"),
        ("category", "Categoria"),
        ("status", "Estado"),
        ("location", "Ubicacion"),
    ]

    def get_queryset(self):
        queryset = EquipmentItem.objects.select_related("category")
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = self.apply_search(queryset, query)
        return queryset

    def apply_search(self, queryset, query):
        return queryset.filter(
            Q(code__icontains=query)
            | Q(name__icontains=query)
            | Q(brand__icontains=query)
            | Q(model__icontains=query)
            | Q(serial_number__icontains=query)
            | Q(location__icontains=query)
            | Q(category__name__icontains=query)
        )


class EquipmentItemCreateView(AdministrationCreateView):
    model = EquipmentItem
    form_class = EquipmentItemForm
    title = "Nuevo equipo"
    success_url = reverse_lazy("core:equipment_item_list")
    cancel_url_name = "core:equipment_item_list"


class EquipmentItemUpdateView(AdministrationUpdateView):
    model = EquipmentItem
    form_class = EquipmentItemForm
    title = "Editar equipo"
    success_url = reverse_lazy("core:equipment_item_list")
    cancel_url_name = "core:equipment_item_list"


class EquipmentLoanListView(AdministrationListView):
    model = EquipmentLoan
    title = "Prestamos de equipos"
    create_url_name = "core:equipment_loan_create"
    edit_url_name = "core:equipment_loan_update"
    search_placeholder = "Buscar por equipo o persona"
    columns = [
        ("item", "Equipo"),
        ("borrower_name", "Recibido por"),
        ("loan_date", "Prestamo"),
        ("due_date", "Esperado"),
        ("status", "Estado"),
    ]

    def get_queryset(self):
        queryset = EquipmentLoan.objects.select_related("item", "borrowed_by")
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = self.apply_search(queryset, query)
        return queryset

    def apply_search(self, queryset, query):
        return queryset.filter(
            Q(item__name__icontains=query)
            | Q(item__code__icontains=query)
            | Q(borrower_name__icontains=query)
            | Q(borrowed_by__first_name__icontains=query)
            | Q(borrowed_by__last_name__icontains=query)
        )


class EquipmentLoanCreateView(AdministrationCreateView):
    model = EquipmentLoan
    form_class = EquipmentLoanForm
    title = "Nuevo prestamo de equipo"
    success_url = reverse_lazy("core:equipment_loan_list")
    cancel_url_name = "core:equipment_loan_list"


class EquipmentLoanUpdateView(AdministrationUpdateView):
    model = EquipmentLoan
    form_class = EquipmentLoanForm
    title = "Editar prestamo de equipo"
    success_url = reverse_lazy("core:equipment_loan_list")
    cancel_url_name = "core:equipment_loan_list"


class ConsumableItemListView(AdministrationListView):
    model = ConsumableItem
    title = "Material gastable"
    create_url_name = "core:consumable_item_create"
    edit_url_name = "core:consumable_item_update"
    search_placeholder = "Buscar material"
    columns = [
        ("name", "Material"),
        ("category", "Categoria"),
        ("quantity_available", "Existencia"),
        ("unit", "Unidad"),
        ("stock_status", "Estado"),
    ]

    def apply_search(self, queryset, query):
        return queryset.filter(Q(name__icontains=query) | Q(category__icontains=query))


class ConsumableItemCreateView(AdministrationCreateView):
    model = ConsumableItem
    form_class = ConsumableItemForm
    title = "Nuevo material gastable"
    success_url = reverse_lazy("core:consumable_item_list")
    cancel_url_name = "core:consumable_item_list"


class ConsumableItemUpdateView(AdministrationUpdateView):
    model = ConsumableItem
    form_class = ConsumableItemForm
    title = "Editar material gastable"
    success_url = reverse_lazy("core:consumable_item_list")
    cancel_url_name = "core:consumable_item_list"


class ConsumableMovementListView(AdministrationListView):
    model = ConsumableMovement
    title = "Movimientos de material"
    create_url_name = "core:consumable_movement_create"
    edit_url_name = "core:consumable_movement_update"
    search_placeholder = "Buscar por material o destino"
    columns = [
        ("date", "Fecha"),
        ("item", "Material"),
        ("movement_type", "Tipo"),
        ("quantity", "Cantidad"),
        ("delivered_to", "Destino"),
    ]

    def get_queryset(self):
        queryset = ConsumableMovement.objects.select_related("item")
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = self.apply_search(queryset, query)
        return queryset

    def apply_search(self, queryset, query):
        return queryset.filter(Q(item__name__icontains=query) | Q(delivered_to__icontains=query) | Q(notes__icontains=query))


class ConsumableMovementCreateView(AdministrationCreateView):
    model = ConsumableMovement
    form_class = ConsumableMovementForm
    title = "Nuevo movimiento de material"
    success_url = reverse_lazy("core:consumable_movement_list")
    cancel_url_name = "core:consumable_movement_list"


class ConsumableMovementUpdateView(AdministrationUpdateView):
    model = ConsumableMovement
    form_class = ConsumableMovementForm
    title = "Editar movimiento de material"
    success_url = reverse_lazy("core:consumable_movement_list")
    cancel_url_name = "core:consumable_movement_list"


class CafeCategoryListView(CafeAccessMixin, AdministrationListView):
    model = CafeCategory
    title = "Categorias de cafeteria"
    create_url_name = "core:cafe_category_create"
    edit_url_name = "core:cafe_category_update"
    search_placeholder = "Buscar categoria"
    columns = [("name", "Categoria"), ("active", "Estado")]

    def apply_search(self, queryset, query):
        return queryset.filter(name__icontains=query)


class CafeCategoryCreateView(CafeAccessMixin, AdministrationCreateView):
    model = CafeCategory
    form_class = CafeCategoryForm
    title = "Nueva categoria de cafeteria"
    success_url = reverse_lazy("core:cafe_category_list")
    cancel_url_name = "core:cafe_category_list"


class CafeCategoryUpdateView(CafeAccessMixin, AdministrationUpdateView):
    model = CafeCategory
    form_class = CafeCategoryForm
    title = "Editar categoria de cafeteria"
    success_url = reverse_lazy("core:cafe_category_list")
    cancel_url_name = "core:cafe_category_list"


class CafeSupplierListView(CafeAccessMixin, AdministrationListView):
    model = CafeSupplier
    title = "Proveedores de cafeteria"
    create_url_name = "core:cafe_supplier_create"
    edit_url_name = "core:cafe_supplier_update"
    search_placeholder = "Buscar proveedor"
    columns = [
        ("name", "Proveedor"),
        ("contact_name", "Contacto"),
        ("phone", "Telefono"),
        ("email", "Correo"),
        ("active", "Estado"),
    ]

    def apply_search(self, queryset, query):
        return queryset.filter(
            Q(name__icontains=query)
            | Q(contact_name__icontains=query)
            | Q(phone__icontains=query)
            | Q(email__icontains=query)
        )


class CafeSupplierCreateView(CafeAccessMixin, AdministrationCreateView):
    model = CafeSupplier
    form_class = CafeSupplierForm
    title = "Nuevo proveedor de cafeteria"
    success_url = reverse_lazy("core:cafe_supplier_list")
    cancel_url_name = "core:cafe_supplier_list"


class CafeSupplierUpdateView(CafeAccessMixin, AdministrationUpdateView):
    model = CafeSupplier
    form_class = CafeSupplierForm
    title = "Editar proveedor de cafeteria"
    success_url = reverse_lazy("core:cafe_supplier_list")
    cancel_url_name = "core:cafe_supplier_list"


class CafeProductListView(CafeAccessMixin, AdministrationListView):
    model = CafeProduct
    title = "Inventario de cafeteria"
    create_url_name = "core:cafe_product_create"
    edit_url_name = "core:cafe_product_update"
    search_placeholder = "Buscar producto o categoria"
    columns = [
        ("name", "Articulo"),
        ("inventory_type", "Tipo"),
        ("category", "Categoria"),
        ("stock_quantity", "Existencia"),
        ("unit", "Unidad"),
        ("sale_price", "Precio"),
        ("stock_status", "Estado"),
    ]

    def get_queryset(self):
        queryset = CafeProduct.objects.select_related("category")
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = self.apply_search(queryset, query)
        return queryset

    def apply_search(self, queryset, query):
        return queryset.filter(Q(name__icontains=query) | Q(category__name__icontains=query))


class CafeProductCreateView(CafeAccessMixin, AdministrationCreateView):
    model = CafeProduct
    form_class = CafeProductForm
    title = "Nuevo producto de cafeteria"
    success_url = reverse_lazy("core:cafe_product_list")
    cancel_url_name = "core:cafe_product_list"

    def form_valid(self, form):
        with transaction.atomic():
            response = super().form_valid(form)
            location = CafeLocation.objects.filter(is_default=True).first()
            if location:
                CafeStockBalance.objects.get_or_create(
                    product=form.instance,
                    location=location,
                    defaults={
                        "quantity": form.instance.stock_quantity,
                        "minimum_quantity": form.instance.minimum_stock,
                    },
                )
        return response


class CafeProductUpdateView(CafeAccessMixin, AdministrationUpdateView):
    model = CafeProduct
    form_class = CafeProductForm
    title = "Editar producto de cafeteria"
    success_url = reverse_lazy("core:cafe_product_list")
    cancel_url_name = "core:cafe_product_list"

    def form_valid(self, form):
        with transaction.atomic():
            response = super().form_valid(form)
            location = CafeLocation.objects.filter(is_default=True).first()
            if location:
                balance, created = CafeStockBalance.objects.get_or_create(
                    product=form.instance,
                    location=location,
                    defaults={
                        "quantity": form.instance.stock_quantity,
                        "minimum_quantity": form.instance.minimum_stock,
                    },
                )
                if not created and balance.minimum_quantity != form.instance.minimum_stock:
                    balance.minimum_quantity = form.instance.minimum_stock
                    balance.save(update_fields=["minimum_quantity", "updated_at"])
        return response


class CafeMovementListView(CafeAccessMixin, AdministrationListView):
    model = CafeMovement
    title = "Historial anterior de movimientos"
    search_placeholder = "Buscar producto, proveedor o referencia"
    columns = [
        ("date", "Fecha"),
        ("product", "Producto"),
        ("movement_type", "Tipo"),
        ("quantity", "Cantidad"),
        ("unit_value", "Valor unitario"),
        ("supplier", "Proveedor"),
        ("reference", "Referencia"),
    ]

    def get_queryset(self):
        queryset = CafeMovement.objects.select_related("product", "supplier", "created_by")
        query = self.request.GET.get("q", "").strip()
        movement_type = self.request.GET.get("type", "").strip()
        if query:
            queryset = self.apply_search(queryset, query)
        if movement_type in {choice[0] for choice in CafeMovement.TYPE_CHOICES}:
            queryset = queryset.filter(movement_type=movement_type)
        return queryset

    def apply_search(self, queryset, query):
        return queryset.filter(
            Q(product__name__icontains=query)
            | Q(supplier__name__icontains=query)
            | Q(reference__icontains=query)
            | Q(notes__icontains=query)
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["movement_types"] = CafeMovement.TYPE_CHOICES
        context["selected_movement_type"] = self.request.GET.get("type", "")
        return context


class CafeMovementCreateView(CafeAccessMixin, AdministrationCreateView):
    model = CafeMovement
    form_class = CafeMovementForm
    template_name = "core/cafe_movement_form.html"
    title = "Registrar compra, venta o ajuste"
    success_url = reverse_lazy("core:cafe_movement_list")
    cancel_url_name = "core:cafe_movement_list"

    def get(self, request, *args, **kwargs):
        messages.info(
            request,
            "Los movimientos históricos ya no registran ventas ni entradas. "
            "Usa compras para recibir productos y cortes para calcular el consumo.",
        )
        return redirect("core:cafe_purchase_create")

    def post(self, request, *args, **kwargs):
        destination = (
            "core:cafe_cut_list"
            if request.POST.get("movement_type") == CafeMovement.TYPE_SALE
            else "core:cafe_purchase_create"
        )
        messages.info(
            request,
            "El movimiento no se guardó. Registra compras como entradas o captura "
            "ventas y existencias dentro de un corte.",
        )
        return redirect(destination)


class CafeLocationListView(CafeAccessMixin, TemplateView):
    template_name = "core/cafe_locations.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["locations"] = CafeLocation.objects.prefetch_related(
            "stock_balances__product"
        )
        context.setdefault("form", CafeLocationForm())
        return context

    def post(self, request, *args, **kwargs):
        form = CafeLocationForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, "La ubicación fue agregada.")
            return redirect("core:cafe_locations")
        return self.render_to_response(self.get_context_data(form=form))


class CafeLocationUpdateView(CafeAccessMixin, UpdateView):
    model = CafeLocation
    form_class = CafeLocationForm
    template_name = "core/cafe_location_form.html"
    success_url = reverse_lazy("core:cafe_location_list")

    def form_valid(self, form):
        messages.success(self.request, "La ubicación fue actualizada.")
        return super().form_valid(form)


class CafeStockAdjustmentView(CafeAccessMixin, TemplateView):
    template_name = "core/cafe_adjustments.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["adjustments"] = CafeStockAdjustment.objects.select_related(
            "product", "location", "recorded_by"
        )[:100]
        context.setdefault("form", CafeStockAdjustmentForm())
        return context

    def post(self, request, *args, **kwargs):
        form = CafeStockAdjustmentForm(request.POST)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))
        try:
            register_stock_adjustment(
                product_id=form.cleaned_data["product"].pk,
                location_id=form.cleaned_data["location"].pk,
                quantity_delta=form.cleaned_data["quantity_delta"],
                reason=form.cleaned_data["reason"],
                user=request.user,
            )
        except ValidationError as error:
            form.add_error(None, error)
            return self.render_to_response(self.get_context_data(form=form))
        messages.success(request, "El ajuste auditado quedó registrado.")
        return redirect("core:cafe_adjustments")


class CafePurchaseListView(CafeAccessMixin, TemplateView):
    template_name = "core/cafe_purchase_list.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["purchases"] = CafePurchase.objects.select_related(
            "supplier", "location", "created_by", "correction_of"
        ).prefetch_related("lines__product")[:100]
        context["can_edit_purchases"] = is_admin_user(self.request.user)
        return context


class CafePurchaseCreateView(CafeAccessMixin, TemplateView):
    template_name = "core/cafe_purchase_form.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.setdefault("form", CafePurchaseForm())
        context.setdefault(
            "line_formset",
            CafePurchaseLineFormSet(prefix="lines"),
        )
        return context

    def post(self, request, *args, **kwargs):
        form = CafePurchaseForm(request.POST)
        line_formset = CafePurchaseLineFormSet(request.POST, prefix="lines")
        if not form.is_valid() or not line_formset.is_valid():
            return self.render_to_response(
                self.get_context_data(form=form, line_formset=line_formset)
            )

        try:
            with transaction.atomic():
                purchase = CafePurchase.objects.create(
                    supplier=form.cleaned_data["supplier"],
                    location=form.cleaned_data["location"],
                    date=form.cleaned_data["date"],
                    invoice_number=form.cleaned_data["invoice_number"].strip(),
                    notes=form.cleaned_data["notes"].strip(),
                    created_by=request.user,
                )
                for line_data in line_formset.cleaned_data:
                    if not line_data:
                        continue
                    CafePurchaseLine.objects.create(
                        purchase=purchase,
                        product=line_data["product"],
                        purchase_unit=line_data["purchase_unit"].strip(),
                        package_quantity=line_data["package_quantity"],
                        base_units_per_package=line_data["base_units_per_package"],
                        package_cost=line_data["package_cost"],
                    )
                post_purchase(purchase.pk, user=request.user)
        except ValidationError as error:
            form.add_error(None, error)
            return self.render_to_response(
                self.get_context_data(form=form, line_formset=line_formset)
            )

        messages.success(request, "La compra se aplicó y actualizó las existencias.")
        return redirect("core:cafe_purchase_list")


class CafePurchaseCorrectionView(CafeAccessMixin, TemplateView):
    template_name = "core/cafe_purchase_form.html"

    def test_func(self):
        return super().test_func() and is_admin_user(self.request.user)

    def get_purchase(self):
        if not hasattr(self, "_purchase"):
            self._purchase = get_object_or_404(
                CafePurchase,
                pk=self.kwargs["pk"],
                status=CafePurchase.STATUS_POSTED,
            )
        return self._purchase

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        purchase = kwargs.get("purchase") or self.get_purchase()
        context["purchase"] = purchase
        context["is_correction"] = True
        context.setdefault(
            "form",
            CafePurchaseCorrectionForm(
                initial={
                    "supplier": purchase.supplier_id,
                    "location": purchase.location_id,
                    "date": purchase.date,
                    "invoice_number": purchase.invoice_number,
                    "notes": purchase.notes,
                }
            ),
        )
        context.setdefault(
            "line_formset",
            CafePurchaseEditLineFormSet(
                prefix="lines",
                initial=[
                    {
                        "product": line.product_id,
                        "purchase_unit": line.purchase_unit,
                        "package_quantity": line.package_quantity,
                        "base_units_per_package": line.base_units_per_package,
                        "package_cost": line.package_cost,
                    }
                    for line in purchase.lines.all()
                ],
            ),
        )
        return context

    def post(self, request, *args, **kwargs):
        purchase = self.get_purchase()
        form = CafePurchaseCorrectionForm(request.POST)
        line_formset = CafePurchaseEditLineFormSet(request.POST, prefix="lines")
        if not form.is_valid() or not line_formset.is_valid():
            return self.render_to_response(
                self.get_context_data(
                    purchase=purchase,
                    form=form,
                    line_formset=line_formset,
                )
            )

        try:
            with transaction.atomic():
                reverse_purchase(
                    purchase.pk,
                    reason=form.cleaned_data["reason"],
                    user=request.user,
                )
                replacement = CafePurchase.objects.create(
                    supplier=form.cleaned_data["supplier"],
                    location=form.cleaned_data["location"],
                    date=form.cleaned_data["date"],
                    invoice_number=form.cleaned_data["invoice_number"].strip(),
                    notes=form.cleaned_data["notes"].strip(),
                    created_by=request.user,
                    correction_of=purchase,
                )
                for line_data in line_formset.cleaned_data:
                    if not line_data:
                        continue
                    CafePurchaseLine.objects.create(
                        purchase=replacement,
                        product=line_data["product"],
                        purchase_unit=line_data["purchase_unit"].strip(),
                        package_quantity=line_data["package_quantity"],
                        base_units_per_package=line_data["base_units_per_package"],
                        package_cost=line_data["package_cost"],
                    )
                post_purchase(replacement.pk, user=request.user)
        except ValidationError as error:
            form.add_error(None, error)
            return self.render_to_response(
                self.get_context_data(
                    purchase=purchase,
                    form=form,
                    line_formset=line_formset,
                )
            )

        messages.success(
            request,
            "La compra fue revertida y su corrección quedó aplicada en el historial.",
        )
        return redirect("core:cafe_purchase_list")


class CafePurchaseReverseView(CafeAccessMixin, TemplateView):
    template_name = "core/cafe_purchase_reverse.html"

    def test_func(self):
        return super().test_func() and is_admin_user(self.request.user)

    def get_purchase(self):
        if not hasattr(self, "_purchase"):
            self._purchase = get_object_or_404(
                CafePurchase,
                pk=self.kwargs["pk"],
                status=CafePurchase.STATUS_POSTED,
            )
        return self._purchase

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["purchase"] = kwargs.get("purchase") or self.get_purchase()
        context.setdefault("form", CafePurchaseReversalForm())
        return context

    def post(self, request, *args, **kwargs):
        purchase = self.get_purchase()
        form = CafePurchaseReversalForm(request.POST)
        if not form.is_valid():
            return self.render_to_response(
                self.get_context_data(purchase=purchase, form=form)
            )

        try:
            reverse_purchase(
                purchase.pk,
                reason=form.cleaned_data["reason"],
                user=request.user,
            )
        except ValidationError as error:
            form.add_error(None, error)
            return self.render_to_response(
                self.get_context_data(purchase=purchase, form=form)
            )

        messages.success(request, "La compra fue anulada y el inventario se actualizó.")
        return redirect("core:cafe_purchase_list")


class CafeTransferListView(CafeAccessMixin, TemplateView):
    template_name = "core/cafe_transfer_list.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["transfers"] = CafeTransfer.objects.select_related(
            "source", "destination", "created_by"
        ).prefetch_related("lines__product")[:100]
        return context


class CafeTransferCreateView(CafeAccessMixin, TemplateView):
    template_name = "core/cafe_transfer_form.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.setdefault("form", CafeTransferForm())
        context.setdefault("line_formset", CafeTransferLineFormSet(prefix="lines"))
        return context

    def post(self, request, *args, **kwargs):
        form = CafeTransferForm(request.POST)
        line_formset = CafeTransferLineFormSet(request.POST, prefix="lines")
        if not form.is_valid() or not line_formset.is_valid():
            return self.render_to_response(
                self.get_context_data(form=form, line_formset=line_formset)
            )

        try:
            with transaction.atomic():
                transfer = CafeTransfer.objects.create(
                    source=form.cleaned_data["source"],
                    destination=form.cleaned_data["destination"],
                    date=form.cleaned_data["date"],
                    notes=form.cleaned_data["notes"].strip(),
                    created_by=request.user,
                )
                for line_data in line_formset.cleaned_data:
                    if not line_data:
                        continue
                    CafeTransferLine.objects.create(
                        transfer=transfer,
                        product=line_data["product"],
                        quantity=line_data["quantity"],
                    )
                post_transfer(transfer.pk, user=request.user)
        except ValidationError as error:
            form.add_error(None, error)
            return self.render_to_response(
                self.get_context_data(form=form, line_formset=line_formset)
            )

        messages.success(request, "El traspaso se aplicó correctamente.")
        return redirect("core:cafe_transfer_list")


class CafeInventoryCutListView(CafeAccessMixin, TemplateView):
    template_name = "core/cafe_cut_list.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["cuts"] = CafeInventoryCut.objects.select_related(
            "location", "opened_by", "closed_by"
        ).prefetch_related("lines")[:100]
        context.setdefault("form", CafeInventoryCutForm())
        return context

    def post(self, request, *args, **kwargs):
        form = CafeInventoryCutForm(request.POST)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))
        try:
            cut = open_inventory_cut(
                location_id=form.cleaned_data["location"].pk,
                period_type=form.cleaned_data["period_type"],
                label=form.cleaned_data["label"].strip(),
                notes=form.cleaned_data["notes"].strip(),
                opened_by=request.user,
            )
        except ValidationError as error:
            form.add_error(None, error)
            return self.render_to_response(self.get_context_data(form=form))
        messages.success(request, "El corte ciego está abierto para captura.")
        return redirect("core:cafe_cut_detail", pk=cut.pk)


class CafeInventoryCutDetailView(CafeAccessMixin, TemplateView):
    template_name = "core/cafe_cut_detail.html"

    def get_cut(self):
        return get_object_or_404(
            CafeInventoryCut.objects.select_related("location").prefetch_related(
                "lines__product"
            ),
            pk=self.kwargs["pk"],
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        cut = context.setdefault("cut", self.get_cut())
        lines = list(cut.lines.select_related("product").all())
        context["lines"] = lines
        count_form = context.setdefault(
            "count_form", CafePhysicalCountsForm(cut_lines=lines)
        )
        context["count_entries"] = [
            (line, count_form[f"product_{line.product_id}"]) for line in lines
        ]
        context["sale_consumables"] = [
            line for line in lines if line.product.is_sale_consumable
        ]
        context.setdefault(
            "sale_consumption_form",
            CafeSaleConsumableUseForm(cut_lines=lines),
        )
        context["sale_consumption_movements"] = CafeInventoryMovement.objects.filter(
            cut_line__cut=cut,
            movement_type=CafeInventoryMovement.TYPE_SALE_USE,
        ).annotate(
            quantity_used=ExpressionWrapper(
                -F("quantity_delta"),
                output_field=DecimalField(max_digits=16, decimal_places=3),
            )
        ).select_related("product", "recorded_by").order_by("created_at", "pk")
        revenue_form = context.setdefault("revenue_form", CafeRevenueForm())
        try:
            revenue = cut.revenue
        except CafeRevenueClosure.DoesNotExist:
            revenue = None
        if revenue and not revenue_form.is_bound:
            revenue_form.initial = {
                "cash_amount": revenue.cash_amount,
                "card_amount": revenue.card_amount,
                "other_amount": revenue.other_amount,
                "notes": revenue.notes,
            }
        context.setdefault("waste_form", CafeWasteForm())
        context.setdefault("revenue_adjustment_form", CafeRevenueAdjustmentForm())
        if cut.status == CafeInventoryCut.STATUS_CLOSED:
            context["revenue"] = revenue
            context["expected_revenue"] = calculate_expected_revenue(lines)
            context["revenue_difference"] = (
                revenue.total_amount - context["expected_revenue"]
            )
            context["cut_cost_total"] = sum(
                (line.period_cost for line in lines), Decimal("0.00")
            )
            context["count_total"] = sum(
                (line.physical_quantity or Decimal("0") for line in lines),
                Decimal("0"),
            )
            context["consumption_total"] = sum(
                (line.total_consumption for line in lines), Decimal("0")
            )
            context["sales_use_total"] = sum(
                (line.sales_consumption_quantity for line in lines),
                Decimal("0"),
            )
            context["waste_total"] = sum(
                (line.documented_waste_quantity for line in lines),
                Decimal("0"),
            )
            context["shortage_total"] = sum(
                (line.unexplained_shortage for line in lines),
                Decimal("0"),
            )
            context["gross_profit"] = calculate_gross_operating_profit(
                revenue.total_amount, context["cut_cost_total"]
            )
        else:
            projected_lines = []
            for line in lines:
                if line.product.is_sale_consumable or line.physical_quantity is None:
                    continue
                movements = CafeInventoryMovement.objects.filter(
                    location=cut.location,
                    product=line.product,
                    created_at__gte=cut.opened_at,
                )
                purchase_quantity = movements.filter(
                    movement_type=CafeInventoryMovement.TYPE_PURCHASE
                ).aggregate(total=Sum("quantity_delta"))["total"] or Decimal("0")
                transfer_in = movements.filter(
                    movement_type=CafeInventoryMovement.TYPE_TRANSFER_IN
                ).aggregate(total=Sum("quantity_delta"))["total"] or Decimal("0")
                transfer_out = movements.filter(
                    movement_type=CafeInventoryMovement.TYPE_TRANSFER_OUT
                ).aggregate(total=Sum("quantity_delta"))["total"] or Decimal("0")
                waste = movements.filter(
                    movement_type=CafeInventoryMovement.TYPE_WASTE
                ).aggregate(total=Sum("quantity_delta"))["total"] or Decimal("0")
                sale_use = movements.filter(
                    movement_type=CafeInventoryMovement.TYPE_SALE_USE
                ).aggregate(total=Sum("quantity_delta"))["total"] or Decimal("0")
                adjustments = movements.filter(
                    movement_type=CafeInventoryMovement.TYPE_ADJUSTMENT
                ).aggregate(total=Sum("quantity_delta"))["total"] or Decimal("0")
                sold = (
                    line.opening_quantity
                    + purchase_quantity
                    + transfer_in
                    - abs(transfer_out)
                    - abs(waste)
                    - abs(sale_use)
                    + adjustments
                    - line.physical_quantity
                )
                if sold > 0:
                    projected_lines.append((line, sold))
            context["expected_revenue"] = sum(
                (sold * line.product.sale_price for line, sold in projected_lines),
                Decimal("0.00"),
            ).quantize(Decimal("0.01"))
            context["projected_sales"] = projected_lines
            context["revenue"] = revenue
            context["revenue_difference"] = (
                revenue.total_amount - context["expected_revenue"]
                if revenue else Decimal("0.00") - context["expected_revenue"]
            )
        return context

    def post(self, request, *args, **kwargs):
        cut = self.get_cut()
        action = request.POST.get("action")
        try:
            if cut.status != CafeInventoryCut.STATUS_OPEN:
                raise ValidationError("El corte está cerrado y no admite cambios.")
            if action == "save_counts":
                response = self._save_counts(request, cut)
            elif action == "save_revenue":
                response = self._save_revenue(request, cut)
            elif action == "record_sale_consumption":
                response = self._record_sale_consumption(request, cut)
            elif action == "record_waste":
                response = self._record_waste(request, cut)
            elif action == "adjust_revenue":
                response = self._adjust_revenue(request, cut)
            elif action == "close_cut":
                close_inventory_cut(cut_id=cut.pk, closed_by=request.user)
                messages.success(request, "El corte se cerró y el consumo quedó calculado.")
                response = None
            else:
                raise ValidationError("Selecciona una operación válida.")
        except ValidationError as error:
            messages.error(request, "; ".join(error.messages))
            return self.render_to_response(self.get_context_data(cut=cut))

        if response is not None:
            return response
        return redirect("core:cafe_cut_detail", pk=cut.pk)

    def _save_counts(self, request, cut):
        lines = list(cut.lines.select_related("product").order_by("product_id"))
        count_form = CafePhysicalCountsForm(request.POST, cut_lines=lines)
        if not count_form.is_valid():
            context = self.get_context_data(cut=cut, count_form=count_form)
            return self.render_to_response(context)
        with transaction.atomic():
            for line in lines:
                record_physical_count(
                    cut_id=cut.pk,
                    product_id=line.product_id,
                    quantity=Decimal(
                        count_form.cleaned_data[f"product_{line.product_id}"]
                    ),
                )
        messages.success(request, "Se guardó el conteo físico.")
        return None

    def _save_revenue(self, request, cut):
        revenue_form = CafeRevenueForm(request.POST)
        if not revenue_form.is_valid():
            return self.render_to_response(
                self.get_context_data(cut=cut, revenue_form=revenue_form)
            )
        record_cut_revenue(
            cut_id=cut.pk,
            cash_amount=revenue_form.cleaned_data["cash_amount"],
            card_amount=revenue_form.cleaned_data["card_amount"],
            other_amount=revenue_form.cleaned_data["other_amount"],
            notes=revenue_form.cleaned_data["notes"].strip(),
            recorded_by=request.user,
        )
        messages.success(request, "Se guardaron los ingresos reportados.")
        return None

    def _adjust_revenue(self, request, cut):
        adjustment_form = CafeRevenueAdjustmentForm(request.POST)
        if not adjustment_form.is_valid():
            return self.render_to_response(
                self.get_context_data(cut=cut, revenue_adjustment_form=adjustment_form)
            )
        try:
            revenue = cut.revenue
        except CafeRevenueClosure.DoesNotExist as error:
            raise ValidationError("Primero registra los ingresos reportados.") from error
        adjustment = adjustment_form.cleaned_data["adjustment_amount"]
        reason = adjustment_form.cleaned_data["reason"].strip()
        new_total = revenue.total_amount + adjustment
        if new_total < 0:
            raise ValidationError("El ajuste no puede dejar ingresos negativos.")
        new_cash = revenue.cash_amount + adjustment
        if new_cash < 0:
            raise ValidationError(
                "El ajuste negativo no puede exceder los ingresos registrados en efectivo."
            )
        revenue.cash_amount = new_cash
        revenue.adjustment_amount = adjustment
        revenue.adjustment_reason = reason
        revenue.adjusted_by = request.user
        revenue.adjusted_at = timezone.now()
        revenue.save()
        messages.success(request, "Se aplicó el ajuste del ingreso y quedó registrado.")
        return None

    def _record_waste(self, request, cut):
        waste_form = CafeWasteForm(request.POST)
        if not waste_form.is_valid():
            return self.render_to_response(
                self.get_context_data(cut=cut, waste_form=waste_form)
            )
        record_waste(
            product_id=waste_form.cleaned_data["product"].pk,
            location_id=cut.location_id,
            quantity=Decimal(waste_form.cleaned_data["quantity"]),
            reason=waste_form.cleaned_data["reason"],
            notes=waste_form.cleaned_data["notes"].strip(),
            cut_id=cut.pk,
            user=request.user,
        )
        messages.success(request, "La merma documentada quedó registrada.")
        return None

    def _record_sale_consumption(self, request, cut):
        lines = list(cut.lines.select_related("product").all())
        form = CafeSaleConsumableUseForm(request.POST, cut_lines=lines)
        if not form.is_valid():
            return self.render_to_response(
                self.get_context_data(cut=cut, sale_consumption_form=form)
            )
        record_sale_consumption(
            cut_id=cut.pk,
            product_id=form.cleaned_data["product"].pk,
            quantity=Decimal(form.cleaned_data["quantity"]),
            notes=form.cleaned_data["notes"],
            user=request.user,
        )
        messages.success(
            request,
            "Se registró el material usado en ventas y se descontó del inventario.",
        )
        return None


class CafeInventoryCutPrintView(CafeInventoryCutDetailView):
    template_name = "core/cafe_cut_print.html"

    def get(self, request, *args, **kwargs):
        cut = self.get_cut()
        if cut.status != CafeInventoryCut.STATUS_CLOSED:
            messages.error(request, "Solo se puede imprimir el resultado de un corte cerrado.")
            return redirect("core:cafe_cut_detail", pk=cut.pk)
        return super().get(request, *args, **kwargs)


class CafeReportView(CafeAccessMixin, TemplateView):
    template_name = "core/cafe_report.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        filter_form = CafeReportFilterForm(self.request.GET or None)
        filters_valid = not self.request.GET or filter_form.is_valid()
        date_from = date_to = None
        if self.request.GET and filters_valid:
            date_from = filter_form.cleaned_data.get("date_from")
            date_to = filter_form.cleaned_data.get("date_to")
        movements = CafeInventoryMovement.objects.select_related(
            "product", "location", "recorded_by"
        )
        purchases = CafePurchase.objects.filter(status=CafePurchase.STATUS_POSTED)
        closed_cuts = CafeInventoryCut.objects.filter(
            status=CafeInventoryCut.STATUS_CLOSED
        )
        cut_lines = CafeInventoryCutLine.objects.filter(
            cut__status=CafeInventoryCut.STATUS_CLOSED
        )
        if filters_valid:
            if date_from:
                movements = movements.filter(effective_date__gte=date_from)
                purchases = purchases.filter(date__gte=date_from)
                closed_cuts = closed_cuts.filter(closed_at__date__gte=date_from)
                cut_lines = cut_lines.filter(cut__closed_at__date__gte=date_from)
            if date_to:
                movements = movements.filter(effective_date__lte=date_to)
                purchases = purchases.filter(date__lte=date_to)
                closed_cuts = closed_cuts.filter(closed_at__date__lte=date_to)
                cut_lines = cut_lines.filter(cut__closed_at__date__lte=date_to)
        else:
            movements = movements.none()
            purchases = purchases.none()
            closed_cuts = closed_cuts.none()
            cut_lines = cut_lines.none()

        if date_from and date_to:
            period_label = f"{date_from:%d/%m/%Y} – {date_to:%d/%m/%Y}"
        elif date_from:
            period_label = f"Desde {date_from:%d/%m/%Y}"
        elif date_to:
            period_label = f"Hasta {date_to:%d/%m/%Y}"
        else:
            period_label = "Todo el historial"

        zero = Decimal("0.00")
        purchases_total = purchases.aggregate(total=Sum("total_amount"))["total"] or zero
        revenue_total = CafeRevenueClosure.objects.filter(
            cut__in=closed_cuts
        ).aggregate(
            total=Sum(
                ExpressionWrapper(
                    F("cash_amount") + F("card_amount") + F("other_amount"),
                    output_field=DecimalField(max_digits=16, decimal_places=2),
                )
            )
        )["total"] or zero
        period_cost = cut_lines.aggregate(total=Sum("period_cost"))["total"] or zero
        sales_consumption_queryset = cut_lines.filter(
            product__is_sale_consumable=True,
            sales_consumption_quantity__gt=0,
        )
        sales_consumption_totals = sales_consumption_queryset.aggregate(
            quantity=Sum("sales_consumption_quantity"),
            cost=Sum(
                ExpressionWrapper(
                    F("sales_consumption_quantity") * F("unit_cost_snapshot"),
                    output_field=DecimalField(max_digits=16, decimal_places=2),
                )
            ),
        )
        sales_consumption_lines = sales_consumption_queryset.select_related(
            "product", "cut", "cut__location"
        ).annotate(
            sales_consumption_cost=ExpressionWrapper(
                F("sales_consumption_quantity") * F("unit_cost_snapshot"),
                output_field=DecimalField(max_digits=16, decimal_places=2),
            )
        ).order_by("-cut__closed_at", "product__name")
        waste_cost_expression = ExpressionWrapper(
            F("documented_waste_quantity") * F("unit_cost_snapshot"),
            output_field=DecimalField(max_digits=16, decimal_places=2),
        )
        waste_totals = cut_lines.aggregate(
            quantity=Sum("documented_waste_quantity"),
            cost=Sum(waste_cost_expression),
        )
        gross_profit = calculate_gross_operating_profit(revenue_total, period_cost)
        top_cost_lines = cut_lines.select_related(
            "product", "cut", "cut__location"
        ).order_by("-period_cost")[:5]
        top_shortage_lines = cut_lines.filter(
            unexplained_shortage__gt=0
        ).select_related(
            "product", "cut", "cut__location"
        ).order_by("-unexplained_shortage")[:5]
        waste_lines = cut_lines.filter(
            documented_waste_quantity__gt=0
        ).annotate(
            waste_cost=waste_cost_expression
        ).select_related(
            "product", "cut", "cut__location"
        ).order_by("-waste_cost", "product__name")[:20]

        products = CafeProduct.objects.select_related("category").filter(active=True)
        low_stock_products = products.filter(
            Q(stock_quantity=0)
            | (Q(minimum_stock__gt=0) & Q(stock_quantity__lte=F("minimum_stock")))
        )
        stock_value = products.aggregate(
            total=Sum(
                ExpressionWrapper(
                    F("stock_quantity")
                    * Case(
                        When(average_unit_cost__gt=0, then=F("average_unit_cost")),
                        default=F("purchase_price"),
                        output_field=DecimalField(max_digits=16, decimal_places=6),
                    ),
                    output_field=DecimalField(max_digits=16, decimal_places=2),
                )
            )
        )["total"]
        context.update(
            {
                "filter_form": filter_form,
                "filters_valid": filters_valid,
                "products_count": products.count(),
                "low_stock_products": low_stock_products,
                "low_stock_count": low_stock_products.count(),
                "stock_value": stock_value or zero,
                "purchases_total": purchases_total,
                "sales_total": revenue_total,
                "period_cost": period_cost,
                "gross_profit": gross_profit,
                "sales_consumption_quantity": (
                    sales_consumption_totals["quantity"] or Decimal("0.000")
                ),
                "sales_consumption_cost": sales_consumption_totals["cost"] or zero,
                "sales_consumption_lines": sales_consumption_lines,
                "waste_quantity_total": waste_totals["quantity"] or Decimal("0.000"),
                "waste_cost_total": waste_totals["cost"] or zero,
                "top_cost_lines": top_cost_lines,
                "top_shortage_lines": top_shortage_lines,
                "waste_lines": waste_lines,
                "movements_count": movements.count(),
                "period_label": period_label,
                "recent_movements": movements.order_by("-effective_date", "-id")[:50],
            }
        )
        return context


class CafeSalesSheetView(CafeAccessMixin, TemplateView):
    template_name = "core/cafe_sales_sheet.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["products"] = CafeProduct.objects.filter(
            active=True,
        ).select_related("category")
        return context


class ExpenseListView(AdministrationListView):
    model = Expense
    title = "Gastos"
    create_url_name = "core:expense_create"
    edit_url_name = "core:expense_update"
    search_placeholder = "Buscar gasto, proveedor o categoria"
    columns = [
        ("date", "Fecha"),
        ("category", "Categoria"),
        ("description", "Descripcion"),
        ("vendor", "Proveedor"),
        ("amount", "Monto"),
        ("payment_method", "Pago"),
    ]

    def apply_search(self, queryset, query):
        return queryset.filter(
            Q(category__icontains=query)
            | Q(description__icontains=query)
            | Q(vendor__icontains=query)
            | Q(cheque_number__icontains=query)
        )


class ExpenseCreateView(AdministrationCreateView):
    model = Expense
    form_class = ExpenseForm
    title = "Nuevo gasto"
    success_url = reverse_lazy("core:expense_list")
    cancel_url_name = "core:expense_list"


class ExpenseUpdateView(AdministrationUpdateView):
    model = Expense
    form_class = ExpenseForm
    title = "Editar gasto"
    success_url = reverse_lazy("core:expense_list")
    cancel_url_name = "core:expense_list"


class ChequeListView(AdministrationListView):
    model = Cheque
    title = "Cheques"
    create_url_name = "core:cheque_create"
    edit_url_name = "core:cheque_update"
    search_placeholder = "Buscar cheque, beneficiario o concepto"
    columns = [
        ("number", "Numero"),
        ("date", "Fecha"),
        ("payee", "Beneficiario"),
        ("concept", "Concepto"),
        ("amount", "Monto"),
        ("status", "Estado"),
    ]

    def apply_search(self, queryset, query):
        return queryset.filter(Q(number__icontains=query) | Q(payee__icontains=query) | Q(concept__icontains=query))


class ChequeCreateView(AdministrationCreateView):
    model = Cheque
    form_class = ChequeForm
    title = "Nuevo cheque"
    success_url = reverse_lazy("core:cheque_list")
    cancel_url_name = "core:cheque_list"


class ChequeUpdateView(AdministrationUpdateView):
    model = Cheque
    form_class = ChequeForm
    title = "Editar cheque"
    success_url = reverse_lazy("core:cheque_list")
    cancel_url_name = "core:cheque_list"


class BankAccountListView(AdministrationListView):
    model = BankAccount
    title = "Cuentas bancarias"
    create_url_name = "core:bank_account_create"
    edit_url_name = "core:bank_account_update"
    search_placeholder = "Buscar banco o cuenta"
    columns = [
        ("name", "Cuenta"),
        ("bank_name", "Banco"),
        ("account_number", "Numero"),
        ("account_type", "Tipo"),
        ("active", "Estado"),
    ]

    def apply_search(self, queryset, query):
        return queryset.filter(
            Q(name__icontains=query) | Q(bank_name__icontains=query) | Q(account_number__icontains=query)
        )


class BankAccountCreateView(AdministrationCreateView):
    model = BankAccount
    form_class = BankAccountForm
    title = "Nueva cuenta bancaria"
    success_url = reverse_lazy("core:bank_account_list")
    cancel_url_name = "core:bank_account_list"


class BankAccountUpdateView(AdministrationUpdateView):
    model = BankAccount
    form_class = BankAccountForm
    title = "Editar cuenta bancaria"
    success_url = reverse_lazy("core:bank_account_list")
    cancel_url_name = "core:bank_account_list"


class BankReconciliationListView(AdministrationListView):
    model = BankReconciliation
    title = "Conciliacion bancaria"
    create_url_name = "core:bank_reconciliation_create"
    edit_url_name = "core:bank_reconciliation_update"
    search_placeholder = "Buscar cuenta o periodo"
    columns = [
        ("period", "Periodo"),
        ("bank_account", "Cuenta"),
        ("statement_balance", "Saldo banco"),
        ("book_balance", "Saldo libro"),
        ("difference", "Diferencia"),
        ("status", "Estado"),
    ]

    def get_queryset(self):
        queryset = BankReconciliation.objects.select_related("bank_account")
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = self.apply_search(queryset, query)
        return queryset

    def apply_search(self, queryset, query):
        return queryset.filter(
            Q(period__icontains=query)
            | Q(bank_account__name__icontains=query)
            | Q(bank_account__bank_name__icontains=query)
            | Q(bank_account__account_number__icontains=query)
        )


class BankReconciliationCreateView(AdministrationCreateView):
    model = BankReconciliation
    form_class = BankReconciliationForm
    title = "Nueva conciliacion bancaria"
    success_url = reverse_lazy("core:bank_reconciliation_list")
    cancel_url_name = "core:bank_reconciliation_list"


class BankReconciliationUpdateView(AdministrationUpdateView):
    model = BankReconciliation
    form_class = BankReconciliationForm
    title = "Editar conciliacion bancaria"
    success_url = reverse_lazy("core:bank_reconciliation_list")
    cancel_url_name = "core:bank_reconciliation_list"


class JournalEntryListView(AdministrationListView):
    model = JournalEntry
    title = "Diario"
    create_url_name = "core:journal_entry_create"
    edit_url_name = "core:journal_entry_update"
    search_placeholder = "Buscar asiento, referencia o cuenta"
    columns = [
        ("date", "Fecha"),
        ("reference", "Referencia"),
        ("description", "Descripcion"),
        ("debit_account", "Debito"),
        ("credit_account", "Credito"),
        ("amount", "Monto"),
    ]

    def apply_search(self, queryset, query):
        return queryset.filter(
            Q(reference__icontains=query)
            | Q(description__icontains=query)
            | Q(debit_account__icontains=query)
            | Q(credit_account__icontains=query)
        )


class JournalEntryCreateView(AdministrationCreateView):
    model = JournalEntry
    form_class = JournalEntryForm
    title = "Nuevo asiento de diario"
    success_url = reverse_lazy("core:journal_entry_list")
    cancel_url_name = "core:journal_entry_list"


class JournalEntryUpdateView(AdministrationUpdateView):
    model = JournalEntry
    form_class = JournalEntryForm
    title = "Editar asiento de diario"
    success_url = reverse_lazy("core:journal_entry_list")
    cancel_url_name = "core:journal_entry_list"


class StaffAssignmentListView(AdministrationListView):
    model = StaffAssignment
    title = "Asignaciones de personal"
    create_url_name = "core:staff_assignment_create"
    edit_url_name = "core:staff_assignment_update"
    search_placeholder = "Buscar empleado, area o funcion"
    columns = [
        ("employee", "Empleado"),
        ("area", "Area"),
        ("role", "Funcion"),
        ("start_date", "Desde"),
        ("end_date", "Hasta"),
        ("active", "Estado"),
    ]

    def get_queryset(self):
        queryset = StaffAssignment.objects.select_related("employee")
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = self.apply_search(queryset, query)
        return queryset

    def apply_search(self, queryset, query):
        return queryset.filter(
            Q(employee__first_name__icontains=query)
            | Q(employee__last_name__icontains=query)
            | Q(area__icontains=query)
            | Q(role__icontains=query)
        )


class StaffAssignmentCreateView(AdministrationCreateView):
    model = StaffAssignment
    form_class = StaffAssignmentForm
    title = "Nueva asignacion de personal"
    success_url = reverse_lazy("core:staff_assignment_list")
    cancel_url_name = "core:staff_assignment_list"


class StaffAssignmentUpdateView(AdministrationUpdateView):
    model = StaffAssignment
    form_class = StaffAssignmentForm
    title = "Editar asignacion de personal"
    success_url = reverse_lazy("core:staff_assignment_list")
    cancel_url_name = "core:staff_assignment_list"


class GuidanceCaseListView(GuidanceListView):
    model = GuidanceCase
    title = "Casos de orientacion"
    create_url_name = "core:guidance_case_create"
    edit_url_name = "core:guidance_case_update"
    search_placeholder = "Buscar por caso, estudiante, responsable o descripcion"
    columns = [
        ("case_number", "Caso"),
        ("section", "Grado/seccion"),
        ("student", "Estudiante"),
        ("case_type", "Tipo"),
        ("priority", "Prioridad"),
        ("opened_at", "Apertura"),
        ("assigned_to", "Responsable"),
        ("status", "Estado"),
    ]
    row_actions = [
        ("Detalle", "core:guidance_case_detail"),
        ("Seguimientos", "core:guidance_followup_list"),
        ("Editar", "core:guidance_case_update"),
    ]

    def get_queryset(self):
        queryset = visible_guidance_cases_for_user(self.request.user, selected_school_year(self.request))
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = self.apply_search(queryset, query)
        return queryset

    def apply_search(self, queryset, query):
        return queryset.filter(
            Q(case_number__icontains=query)
            | Q(student__first_name__icontains=query)
            | Q(student__last_name__icontains=query)
            | Q(student__document_id__icontains=query)
            | Q(assigned_to__first_name__icontains=query)
            | Q(assigned_to__last_name__icontains=query)
            | Q(summary__icontains=query)
            | Q(reported_by__icontains=query)
        )


class GuidanceCaseCreateView(GuidanceCreateView):
    model = GuidanceCase
    form_class = GuidanceCaseForm
    title = "Nuevo caso de orientacion"
    success_url = reverse_lazy("core:guidance_case_list")
    cancel_url_name = "core:guidance_case_list"

    def form_valid(self, form):
        response = super().form_valid(form)
        teacher = getattr(self.request.user, "teacher_profile", None)
        if teacher and not teacher.is_guidance_counselor and self.object.section_id and not self.object.assigned_to_id:
            if (
                self.object.section.responsible_id
                and self.object.section.responsible.is_guidance_counselor
                and self.object.section.responsible.active
            ):
                self.object.assigned_to = self.object.section.responsible
                self.object.save(update_fields=["assigned_to", "updated_at"])
                return response
            counselor_assignment = (
                TeachingAssignment.objects.filter(
                    section=self.object.section,
                    teacher__is_guidance_counselor=True,
                    teacher__active=True,
                    active=True,
                )
                .select_related("teacher")
                .order_by("teacher__last_name", "teacher__first_name")
                .first()
            )
            if counselor_assignment:
                self.object.assigned_to = counselor_assignment.teacher
                self.object.save(update_fields=["assigned_to", "updated_at"])
        return response


class GuidanceCaseUpdateView(GuidanceUpdateView):
    model = GuidanceCase
    form_class = GuidanceCaseForm
    title = "Editar caso de orientacion"
    success_url = reverse_lazy("core:guidance_case_list")
    cancel_url_name = "core:guidance_case_list"

    def get_queryset(self):
        return visible_guidance_cases_for_user(self.request.user, selected_school_year(self.request))


class GuidanceCaseDetailView(GuidanceAccessMixin, DetailView):
    model = GuidanceCase
    template_name = "core/guidance_case_detail.html"
    context_object_name = "case"

    def get_queryset(self):
        return visible_guidance_cases_for_user(self.request.user, selected_school_year(self.request)).prefetch_related("followups", "followups__attended_by")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        teacher = getattr(self.request.user, "teacher_profile", None)
        context["can_claim_case"] = (
            teacher is not None
            and teacher.is_guidance_counselor
            and self.object.assigned_to_id is None
            and self.object.status != GuidanceCase.STATUS_CLOSED
        )
        context["can_register_followup"] = can_register_guidance_followup(self.request.user, self.object)
        context["can_print_case"] = can_print_guidance_case(self.request.user, self.object)
        return context


class GuidanceCasePrintView(GuidanceAccessMixin, View):
    def get(self, request, pk):
        guidance_case = get_object_or_404(
            visible_guidance_cases_for_user(request.user, selected_school_year(request)).prefetch_related("followups", "followups__attended_by"),
            pk=pk,
        )
        if not can_print_guidance_case(request.user, guidance_case):
            messages.error(request, "La impresion del expediente corresponde al orientador responsable o a administracion.")
            return redirect("core:guidance_case_detail", pk=guidance_case.pk)
        content = build_guidance_case_pdf(guidance_case)
        response = HttpResponse(content, content_type="application/pdf")
        response["Content-Disposition"] = f'inline; filename="{guidance_case.case_number}.pdf"'
        return response


class GuidanceCaseClaimView(GuidanceAccessMixin, View):
    def post(self, request, pk):
        teacher = getattr(request.user, "teacher_profile", None)
        guidance_case = get_object_or_404(visible_guidance_cases_for_user(request.user, selected_school_year(request)), pk=pk)
        if not teacher or not teacher.is_guidance_counselor:
            messages.error(request, "Solo un orientador o psicologo puede conectar un caso.")
            return redirect("core:guidance_case_detail", pk=guidance_case.pk)
        if guidance_case.assigned_to_id and guidance_case.assigned_to_id != teacher.pk:
            messages.error(request, "Este caso ya esta asignado a otro orientador o psicologo.")
            return redirect("core:guidance_case_detail", pk=guidance_case.pk)
        if guidance_case.status == GuidanceCase.STATUS_CLOSED:
            messages.error(request, "No se puede conectar un caso cerrado.")
            return redirect("core:guidance_case_detail", pk=guidance_case.pk)
        guidance_case.assigned_to = teacher
        guidance_case.status = GuidanceCase.STATUS_IN_PROGRESS
        guidance_case.save(update_fields=["assigned_to", "status", "updated_at"])
        messages.success(request, "Caso conectado correctamente. Ya puedes registrar los datos y seguimientos.")
        return redirect("core:guidance_case_detail", pk=guidance_case.pk)


class GuidanceFollowUpListView(GuidanceListView):
    model = GuidanceFollowUp
    title = "Seguimientos de orientacion"
    create_url_name = "core:guidance_followup_create"
    edit_url_name = "core:guidance_followup_update"
    search_placeholder = "Buscar por caso, estudiante, participantes o notas"
    columns = [
        ("date", "Fecha"),
        ("guidance_case", "Caso"),
        ("student", "Estudiante"),
        ("intervention_type", "Tipo"),
        ("attended_by", "Atendido por"),
        ("next_date", "Proxima fecha"),
    ]

    def dispatch(self, request, *args, **kwargs):
        self.guidance_case = None
        case_pk = self.kwargs.get("case_pk")
        if case_pk:
            self.guidance_case = get_object_or_404(visible_guidance_cases_for_user(request.user, selected_school_year(request)), pk=case_pk)
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        visible_cases = visible_guidance_cases_for_user(self.request.user, selected_school_year(self.request))
        queryset = GuidanceFollowUp.objects.filter(guidance_case__in=visible_cases).select_related(
            "guidance_case",
            "guidance_case__student",
            "attended_by",
        )
        if self.guidance_case is not None:
            queryset = queryset.filter(guidance_case=self.guidance_case)
        query = self.request.GET.get("q", "").strip()
        if query:
            queryset = self.apply_search(queryset, query)
        return queryset

    def apply_search(self, queryset, query):
        return queryset.filter(
            Q(guidance_case__case_number__icontains=query)
            | Q(guidance_case__student__first_name__icontains=query)
            | Q(guidance_case__student__last_name__icontains=query)
            | Q(participants__icontains=query)
            | Q(notes__icontains=query)
            | Q(next_steps__icontains=query)
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if not can_register_guidance_followup(self.request.user, self.guidance_case):
            context["create_url_name"] = ""
        if self.guidance_case is not None:
            context["title"] = f"Seguimientos - {self.guidance_case.case_number}"
            if can_register_guidance_followup(self.request.user, self.guidance_case):
                context["create_url_name"] = "core:guidance_followup_case_create"
                context["create_url_args"] = [self.guidance_case.pk]
            context["empty_message"] = "Este caso existe, pero todavia no tiene seguimientos registrados."
        return context


class GuidanceFollowUpCreateView(GuidanceCreateView):
    model = GuidanceFollowUp
    form_class = GuidanceFollowUpForm
    title = "Nuevo seguimiento"
    success_url = reverse_lazy("core:guidance_followup_list")
    cancel_url_name = "core:guidance_followup_list"

    def dispatch(self, request, *args, **kwargs):
        self.guidance_case = None
        case_pk = self.kwargs.get("case_pk")
        if case_pk:
            self.guidance_case = get_object_or_404(visible_guidance_cases_for_user(request.user, selected_school_year(request)), pk=case_pk)
            if not can_register_guidance_followup(request.user, self.guidance_case):
                messages.error(request, "Puedes visualizar los seguimientos de este caso, pero el registro corresponde a orientacion o psicologia.")
                return redirect("core:guidance_case_detail", pk=self.guidance_case.pk)
            self.success_url = reverse_lazy("core:guidance_followup_list", kwargs={"case_pk": self.guidance_case.pk})
            self.cancel_url_name = "core:guidance_followup_list"
        elif not can_register_guidance_followup(request.user):
            messages.error(request, "El registro de seguimientos corresponde a orientacion o psicologia.")
            return redirect("core:guidance_case_list")
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        if self.guidance_case is not None:
            kwargs["guidance_case"] = self.guidance_case
        return kwargs

    def form_valid(self, form):
        response = super().form_valid(form)
        guidance_case = self.object.guidance_case
        if guidance_case.status == GuidanceCase.STATUS_OPEN:
            guidance_case.status = GuidanceCase.STATUS_IN_PROGRESS
            guidance_case.save(update_fields=["status", "updated_at"])
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.guidance_case is not None:
            context["title"] = f"Nuevo seguimiento - {self.guidance_case.case_number}"
            context["cancel_url_name"] = "core:guidance_followup_list"
            context["cancel_url_args"] = [self.guidance_case.pk]
        return context


class GuidanceFollowUpUpdateView(GuidanceUpdateView):
    model = GuidanceFollowUp
    form_class = GuidanceFollowUpForm
    title = "Editar seguimiento"
    success_url = reverse_lazy("core:guidance_followup_list")
    cancel_url_name = "core:guidance_followup_list"

    def get_queryset(self):
        visible_cases = visible_guidance_cases_for_user(self.request.user, selected_school_year(self.request))
        return GuidanceFollowUp.objects.filter(guidance_case__in=visible_cases)


class TeacherListView(PersonListView):
    model = Teacher
    title = "Docentes"
    section_label = "Gestion de docentes"
    create_url_name = "core:teacher_create"
    edit_url_name = "core:teacher_update"
    search_placeholder = "Buscar por nombre, cedula o correo"

    def get_queryset(self):
        queryset = super().get_queryset()
        return sorted(queryset, key=teacher_order_key)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        for order_number, teacher in enumerate(context["object_list"], start=1):
            teacher.order_number = order_number
        return context


class TeacherCreateView(PersonCreateView):
    model = Teacher
    form_class = TeacherForm
    title = "Nuevo docente"
    success_url = reverse_lazy("core:teacher_list")
    cancel_url_name = "core:teacher_list"


class TeacherUpdateView(PersonUpdateView):
    model = Teacher
    form_class = TeacherForm
    title = "Editar docente"
    success_url = reverse_lazy("core:teacher_list")
    cancel_url_name = "core:teacher_list"


class AdministrativeEmployeeListView(PersonListView):
    model = AdministrativeEmployee
    title = "Personal administrativo"
    section_label = "Gestion de personal administrativo"
    create_url_name = "core:employee_create"
    edit_url_name = "core:employee_update"
    search_placeholder = "Buscar por nombre, cedula o correo"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        for order_number, employee in enumerate(context["object_list"], start=1):
            employee.order_number = order_number
        return context


class AdministrativeEmployeeCreateView(PersonCreateView):
    model = AdministrativeEmployee
    form_class = AdministrativeEmployeeForm
    title = "Nuevo empleado administrativo"
    success_url = reverse_lazy("core:employee_list")
    cancel_url_name = "core:employee_list"


class AdministrativeEmployeeUpdateView(PersonUpdateView):
    model = AdministrativeEmployee
    form_class = AdministrativeEmployeeForm
    title = "Editar empleado administrativo"
    success_url = reverse_lazy("core:employee_list")
    cancel_url_name = "core:employee_list"
