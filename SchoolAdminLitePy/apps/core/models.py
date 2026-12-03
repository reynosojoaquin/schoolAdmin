from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator, MinValueValidator
from django.conf import settings
from django.db import models, transaction
from django.utils import timezone


class TimeStampedModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class LocalBackupJob(TimeStampedModel):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    STATUS_CHOICES = [
        (QUEUED, "En cola"),
        (RUNNING, "En proceso"),
        (COMPLETED, "Completado"),
        (FAILED, "Fallido"),
    ]

    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="local_backup_jobs",
    )
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=QUEUED)
    message = models.TextField(blank=True)
    backup_name = models.CharField(max_length=80, blank=True)
    onedrive_uploaded = models.BooleanField(default=False)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "solicitud de respaldo local"
        verbose_name_plural = "solicitudes de respaldos locales"


class OneDriveConnection(TimeStampedModel):
    token_cache_encrypted = models.TextField()
    account_username = models.CharField(max_length=254, blank=True)

    class Meta:
        verbose_name = "conexion de OneDrive"
        verbose_name_plural = "conexion de OneDrive"

    def __str__(self):
        return self.account_username or "OneDrive"


class OneDriveAppSettings(TimeStampedModel):
    client_id = models.CharField(max_length=128)
    tenant_id = models.CharField(max_length=255)
    client_secret_encrypted = models.TextField()
    redirect_uri = models.URLField(max_length=500)
    backup_folder = models.CharField(max_length=500, default="SchoolAdmin/Backups")

    class Meta:
        verbose_name = "configuracion de aplicacion OneDrive"
        verbose_name_plural = "configuracion de aplicacion OneDrive"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get_solo(cls):
        configuration, _ = cls.objects.get_or_create(pk=1)
        return configuration

    def __str__(self):
        return self.client_id


class SystemConfiguration(TimeStampedModel):
    institution_name = models.CharField(
        "nombre del centro",
        max_length=180,
        default="Liceo Secundario Coronel Rafael T. Fernandez Dominguez",
    )
    current_school_year = models.CharField("ano escolar actual", max_length=20, default="2026-2027")
    logo = models.FileField(
        "logo institucional",
        upload_to="branding/",
        blank=True,
        validators=[FileExtensionValidator(["png", "jpg", "jpeg", "webp"])],
    )
    center_seal = models.FileField(
        "sello digital del centro",
        upload_to="branding/seals/",
        blank=True,
        validators=[FileExtensionValidator(["png", "jpg", "jpeg", "webp"])],
    )

    class Meta:
        verbose_name = "configuracion del sistema"
        verbose_name_plural = "configuracion del sistema"

    def save(self, *args, **kwargs):
        self.pk = 1
        super().save(*args, **kwargs)

    @classmethod
    def get_solo(cls):
        configuration, _ = cls.objects.get_or_create(pk=1)
        return configuration

    def __str__(self):
        return self.institution_name


class RegistryReportConfiguration(TimeStampedModel):
    course = models.ForeignKey(
        "Course",
        on_delete=models.CASCADE,
        related_name="registry_report_configurations",
        verbose_name="grado",
    )
    school_year = models.CharField("ano escolar", max_length=20)
    center_name = models.CharField(
        "nombre del centro en el reporte",
        max_length=180,
        blank=True,
        help_text="Si se deja vacio, se usa el nombre institucional general.",
    )
    annual_phrase = models.CharField(
        "frase del ano",
        max_length=240,
        default="APRENDAMOS JUNTOS",
        blank=True,
    )
    logo = models.FileField(
        "logo del grado",
        upload_to="registry_reports/",
        blank=True,
        validators=[FileExtensionValidator(["png", "jpg", "jpeg", "webp"])],
    )
    director_signature = models.FileField(
        "firma del director",
        upload_to="registry_reports/signatures/",
        blank=True,
        validators=[FileExtensionValidator(["png", "jpg", "jpeg", "webp"])],
    )
    class Meta:
        ordering = ["-school_year", "course__name"]
        constraints = [
            models.UniqueConstraint(
                fields=["course", "school_year"],
                name="unique_registry_report_configuration",
            )
        ]
        verbose_name = "personalizacion de reporte de registro"
        verbose_name_plural = "personalizaciones de reportes de registro"

    def __str__(self):
        return f"{self.course} - {self.school_year}"


class Province(TimeStampedModel):
    nationality = models.ForeignKey(
        "Nationality",
        on_delete=models.PROTECT,
        related_name="provinces",
        verbose_name="nacionalidad",
    )
    name = models.CharField("nombre", max_length=120)

    class Meta:
        ordering = ["nationality__name", "name"]
        unique_together = [("nationality", "name")]
        verbose_name = "provincia o estado"
        verbose_name_plural = "provincias o estados"

    def __str__(self):
        return self.name


class City(TimeStampedModel):
    province = models.ForeignKey(
        Province,
        on_delete=models.PROTECT,
        related_name="cities",
        verbose_name="provincia",
    )
    name = models.CharField("nombre", max_length=120)

    class Meta:
        ordering = ["province__name", "name"]
        unique_together = [("province", "name")]
        verbose_name = "ciudad"
        verbose_name_plural = "ciudades"

    def __str__(self):
        return f"{self.name}, {self.province}"


class Sector(TimeStampedModel):
    city = models.ForeignKey(
        City,
        on_delete=models.PROTECT,
        related_name="sectors",
        verbose_name="ciudad",
    )
    name = models.CharField("nombre", max_length=120)

    class Meta:
        ordering = ["city__name", "name"]
        unique_together = [("city", "name")]
        verbose_name = "sector"
        verbose_name_plural = "sectores"

    def __str__(self):
        return f"{self.name}, {self.city.name}"


class Nationality(TimeStampedModel):
    name = models.CharField("nombre", max_length=120, unique=True)
    legacy_id = models.IntegerField("id anterior", null=True, blank=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "nacionalidad"
        verbose_name_plural = "nacionalidades"

    def __str__(self):
        return self.name


class Birthplace(TimeStampedModel):
    name = models.CharField("nombre", max_length=120, unique=True)
    legacy_id = models.IntegerField("id anterior", null=True, blank=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "lugar de nacimiento"
        verbose_name_plural = "lugares de nacimiento"

    def __str__(self):
        return self.name


class PersonBase(TimeStampedModel):
    GENDER_CHOICES = [
        ("Masculino", "Masculino"),
        ("Femenino", "Femenino"),
    ]

    MARITAL_STATUS_CHOICES = [
        ("Soltero/a", "Soltero/a"),
        ("Casado/a", "Casado/a"),
        ("Union libre", "Unión libre"),
        ("Divorciado/a", "Divorciado/a"),
        ("Viudo/a", "Viudo/a"),
        ("Separado/a", "Separado/a"),
    ]

    first_name = models.CharField("nombres", max_length=120)
    last_name = models.CharField("apellidos", max_length=120)
    document_id = models.CharField("cedula", max_length=20, blank=True)
    active = models.BooleanField("activo", default=True)
    email = models.EmailField("correo", blank=True)
    gender = models.CharField(
        "sexo",
        max_length=20,
        choices=GENDER_CHOICES,
        blank=True,
    )
    photo_url = models.FileField("foto", upload_to="people/photos/", blank=True)
    nationality = models.ForeignKey(
        Nationality,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="%(class)s_people",
        verbose_name="nacionalidad",
    )
    marital_status = models.CharField(
        "estado civil",
        max_length=60,
        choices=MARITAL_STATUS_CHOICES,
        blank=True,
    )
    license_number = models.CharField("licencia", max_length=80, blank=True)
    birth_province = models.ForeignKey(
        Province,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="%(class)s_birth_province_people",
        verbose_name="provincia de nacimiento",
    )
    birthplace = models.ForeignKey(
        City,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="%(class)s_people",
        verbose_name="ciudad de nacimiento",
    )
    birth_date = models.DateField("fecha de nacimiento", null=True, blank=True)

    class Meta:
        abstract = True

    def __str__(self):
        return f"{self.first_name} {self.last_name}".strip()

    @property
    def initials(self):
        first = self.first_name[:1] if self.first_name else ""
        last = self.last_name[:1] if self.last_name else ""
        return f"{first}{last}".upper() or "?"

    @property
    def photo_display_url(self):
        if not self.photo_url:
            return ""
        value = str(self.photo_url)
        if value.startswith(("http://", "https://", "/")):
            return value
        return self.photo_url.url


class AddressType(TimeStampedModel):
    description = models.CharField("descripcion", max_length=120, unique=True)

    class Meta:
        ordering = ["description"]
        verbose_name = "tipo de direccion"
        verbose_name_plural = "tipos de direccion"

    def __str__(self):
        return self.description


class PhoneType(TimeStampedModel):
    description = models.CharField("descripcion", max_length=120, unique=True)

    class Meta:
        ordering = ["description"]
        verbose_name = "tipo de telefono"
        verbose_name_plural = "tipos de telefono"

    def __str__(self):
        return self.description


class ContactType(TimeStampedModel):
    description = models.CharField("descripcion", max_length=120, unique=True)

    class Meta:
        ordering = ["description"]
        verbose_name = "tipo de contacto"
        verbose_name_plural = "tipos de contacto"

    def __str__(self):
        return self.description


class AccessRule(TimeStampedModel):
    name = models.CharField("nombre", max_length=120, unique=True)

    class Meta:
        permissions = [
            ("manage_users_roles", "Puede gestionar usuarios y roles"),
            ("manage_people", "Puede gestionar estudiantes, docentes y personal"),
            ("manage_academic_setup", "Puede gestionar cursos, secciones, asignaturas y docencia"),
            ("view_schedule_generation", "Puede ver las opciones de generacion de horarios"),
            ("view_all_academic", "Puede ver todas las secciones y calificaciones"),
            ("view_own_sections", "Puede ver sus secciones asignadas"),
            ("edit_grades", "Puede editar calificaciones"),
            ("import_grades", "Puede importar calificaciones desde Excel"),
            ("view_grade_stats", "Puede ver estadisticas de calificaciones"),
            ("view_all_school_years", "Puede ver informacion de todos los anos escolares"),
            # Coordinacion Administrativa
            ("manage_admin_inventory", "Puede gestionar inventario de equipos"),
            ("manage_admin_consumables", "Puede gestionar material gastable y movimientos"),
            ("manage_cafeteria", "Puede gestionar el inventario de la cafeteria"),
            ("manage_admin_finance", "Puede gestionar gastos, cheques y cuentas bancarias"),
            ("manage_admin_staff", "Puede gestionar asignaciones de personal administrativo"),
            # Orientacion
            ("manage_guidance_cases", "Puede gestionar casos y seguimientos de orientacion"),
            ("view_all_people", "Puede ver informacion de todos los estudiantes y docentes"),
            # Coordinacion Academica
            ("manage_registry_reports", "Puede gestionar reportes de registro academico"),
        ]
        verbose_name = "regla de acceso"
        verbose_name_plural = "reglas de acceso"

    def __str__(self):
        return self.name


class Course(TimeStampedModel):
    name = models.CharField("nombre", max_length=120, unique=True)
    responsible = models.ForeignKey(
        "Teacher",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="responsible_courses",
        verbose_name="docente responsable",
    )
    active = models.BooleanField("activo", default=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "curso"
        verbose_name_plural = "cursos"

    def __str__(self):
        return self.name

    @property
    def active_sections_count(self):
        return self.sections.filter(active=True).count()

    @property
    def active_students_count(self):
        return self.enrollments.filter(active=True).count()


class Section(TimeStampedModel):
    course = models.ForeignKey(
        Course,
        on_delete=models.CASCADE,
        related_name="sections",
        verbose_name="curso",
    )
    name = models.CharField("seccion", max_length=20)
    school_year = models.CharField("ano escolar", max_length=20, blank=True)
    responsible = models.ForeignKey(
        "Teacher",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sections",
        verbose_name="docente guia",
    )
    teacher_signature = models.FileField(
        "firma del maestro encargado",
        upload_to="registry_reports/signatures/",
        blank=True,
        validators=[FileExtensionValidator(["png", "jpg", "jpeg", "webp"])],
    )
    active = models.BooleanField("activa", default=True)

    class Meta:
        ordering = ["course__name", "name", "-school_year"]
        unique_together = [("course", "name", "school_year")]
        verbose_name = "seccion"
        verbose_name_plural = "secciones"

    def __str__(self):
        label = f"{self.course}{self.name}"
        return f"{label} ({self.school_year})" if self.school_year else label

    @property
    def active_students_count(self):
        return self.enrollments.filter(active=True).count()

    @property
    def active_assignments_count(self):
        return self.teaching_assignments.filter(active=True).count()


class Subject(TimeStampedModel):
    section = models.ForeignKey(
        Section,
        on_delete=models.PROTECT,
        related_name="subjects",
        verbose_name="seccion",
    )
    name = models.CharField("nombre", max_length=120)
    weekly_hours = models.PositiveSmallIntegerField("horas semanales", default=0)
    include_in_registry_reports = models.BooleanField(
        "mostrar en reportes de registro",
        default=True,
        help_text="Desactiva esta opcion para ocultar la asignatura de boletines, RCF y actas finales.",
    )
    responsible = models.ForeignKey(
        "Teacher",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="responsible_subjects",
        verbose_name="docente responsable",
    )

    class Meta:
        ordering = ["section__course__name", "section__name", "name"]
        unique_together = [("section", "name")]
        verbose_name = "asignatura"
        verbose_name_plural = "asignaturas"

    def __str__(self):
        return f"{self.name} - {self.section}"

    @property
    def active_assignments_count(self):
        return self.teaching_assignments.filter(active=True).count()


class TeachingAssignment(TimeStampedModel):
    section = models.ForeignKey(
        Section,
        on_delete=models.CASCADE,
        related_name="teaching_assignments",
        verbose_name="seccion",
    )
    subject = models.ForeignKey(
        Subject,
        on_delete=models.CASCADE,
        related_name="teaching_assignments",
        verbose_name="asignatura",
    )
    teacher = models.ForeignKey(
        "Teacher",
        on_delete=models.PROTECT,
        related_name="teaching_assignments",
        verbose_name="docente",
    )
    active = models.BooleanField("activa", default=True)

    class Meta:
        ordering = ["section__course__name", "section__name", "subject__name"]
        unique_together = [("section", "subject")]
        verbose_name = "asignacion docente"
        verbose_name_plural = "asignaciones docentes"

    def __str__(self):
        return f"{self.section} - {self.subject.name} - {self.teacher}"

    def clean(self):
        if self.section_id and self.subject_id and self.subject.section_id != self.section_id:
            raise ValidationError("La asignatura debe pertenecer a la misma seccion.")


class Student(PersonBase):
    sigerd_id = models.CharField("codigo SIGERD", max_length=40, blank=True)
    phone = models.CharField("telefono", max_length=30, blank=True)
    promoted = models.BooleanField("promovido", default=False)
    new_admission = models.BooleanField("nuevo ingreso", default=False)
    sector = models.ForeignKey(
        Sector,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="students",
        verbose_name="sector",
    )

    class Meta:
        ordering = ["last_name", "first_name"]
        indexes = [
            models.Index(fields=["document_id"], name="core_student_doc_idx"),
            models.Index(fields=["sigerd_id"], name="core_student_sigerd_idx"),
        ]
        verbose_name = "estudiante"
        verbose_name_plural = "estudiantes"


class Teacher(PersonBase):
    is_guidance_counselor = models.BooleanField("es orientador/psicologo", default=False)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="teacher_profile",
        verbose_name="usuario del sistema",
    )

    class Meta:
        ordering = ["last_name", "first_name"]
        verbose_name = "docente"
        verbose_name_plural = "docentes"


class EmployeeType(TimeStampedModel):
    name = models.CharField("nombre", max_length=120, unique=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "tipo de empleado"
        verbose_name_plural = "tipos de empleado"

    def __str__(self):
        return self.name


class EmployeePosition(TimeStampedModel):
    employee_type = models.ForeignKey(
        EmployeeType,
        on_delete=models.PROTECT,
        related_name="positions",
        verbose_name="tipo de empleado",
    )
    name = models.CharField("nombre", max_length=120)

    class Meta:
        ordering = ["employee_type__name", "name"]
        unique_together = [("employee_type", "name")]
        verbose_name = "posicion de empleado"
        verbose_name_plural = "posiciones de empleados"

    def __str__(self):
        return f"{self.name} - {self.employee_type}"


class AdministrativeEmployee(PersonBase):
    employee_type = models.ForeignKey(
        EmployeeType,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="administrative_employees",
        verbose_name="tipo de empleado",
    )
    position = models.ForeignKey(
        EmployeePosition,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="administrative_employees",
        verbose_name="posicion",
    )
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="administrative_employee_profile",
        verbose_name="usuario del sistema",
    )

    class Meta:
        ordering = ["last_name", "first_name"]
        verbose_name = "empleado administrativo"
        verbose_name_plural = "empleados administrativos"


class EquipmentCategory(TimeStampedModel):
    name = models.CharField("nombre", max_length=120, unique=True)
    description = models.TextField("descripcion", blank=True)
    active = models.BooleanField("activo", default=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "categoria de equipo"
        verbose_name_plural = "categorias de equipos"

    def __str__(self):
        return self.name


class EquipmentItem(TimeStampedModel):
    STATUS_AVAILABLE = "available"
    STATUS_LOANED = "loaned"
    STATUS_MAINTENANCE = "maintenance"
    STATUS_RETIRED = "retired"
    STATUS_CHOICES = [
        (STATUS_AVAILABLE, "Disponible"),
        (STATUS_LOANED, "Prestado"),
        (STATUS_MAINTENANCE, "Mantenimiento"),
        (STATUS_RETIRED, "Retirado"),
    ]

    code = models.CharField("codigo", max_length=60, unique=True)
    name = models.CharField("nombre", max_length=160)
    category = models.ForeignKey(
        EquipmentCategory,
        on_delete=models.PROTECT,
        related_name="items",
        verbose_name="categoria",
    )
    brand = models.CharField("marca", max_length=120, blank=True)
    model = models.CharField("modelo", max_length=120, blank=True)
    serial_number = models.CharField("numero de serie", max_length=120, blank=True)
    location = models.CharField("ubicacion", max_length=160, blank=True)
    acquisition_date = models.DateField("fecha de adquisicion", null=True, blank=True)
    status = models.CharField("estado", max_length=20, choices=STATUS_CHOICES, default=STATUS_AVAILABLE)
    notes = models.TextField("notas", blank=True)

    class Meta:
        ordering = ["name", "code"]
        verbose_name = "equipo"
        verbose_name_plural = "equipos"

    def __str__(self):
        return f"{self.name} ({self.code})"


class EquipmentLoan(TimeStampedModel):
    STATUS_ACTIVE = "active"
    STATUS_RETURNED = "returned"
    STATUS_OVERDUE = "overdue"
    STATUS_CHOICES = [
        (STATUS_ACTIVE, "Activo"),
        (STATUS_RETURNED, "Devuelto"),
        (STATUS_OVERDUE, "Vencido"),
    ]

    item = models.ForeignKey(EquipmentItem, on_delete=models.PROTECT, related_name="loans", verbose_name="equipo")
    borrowed_by = models.ForeignKey(
        AdministrativeEmployee,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="equipment_loans",
        verbose_name="empleado responsable",
    )
    borrower_name = models.CharField("recibido por", max_length=160)
    loan_date = models.DateField("fecha de prestamo")
    due_date = models.DateField("fecha de devolucion esperada", null=True, blank=True)
    return_date = models.DateField("fecha de devolucion", null=True, blank=True)
    status = models.CharField("estado", max_length=20, choices=STATUS_CHOICES, default=STATUS_ACTIVE)
    notes = models.TextField("notas", blank=True)

    class Meta:
        ordering = ["-loan_date", "item__name"]
        verbose_name = "prestamo de equipo"
        verbose_name_plural = "prestamos de equipos"

    def __str__(self):
        return f"{self.item} - {self.borrower_name}"

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        new_status = EquipmentItem.STATUS_LOANED
        if self.status == self.STATUS_RETURNED or self.return_date:
            new_status = EquipmentItem.STATUS_AVAILABLE
        if self.item.status != new_status:
            self.item.status = new_status
            self.item.save(update_fields=["status", "updated_at"])


class ConsumableItem(TimeStampedModel):
    name = models.CharField("nombre", max_length=160, unique=True)
    category = models.CharField("categoria", max_length=120, blank=True)
    unit = models.CharField("unidad", max_length=40, default="unidad")
    quantity_available = models.DecimalField("existencia", max_digits=10, decimal_places=2, default=0)
    minimum_stock = models.DecimalField("minimo", max_digits=10, decimal_places=2, default=0)
    active = models.BooleanField("activo", default=True)
    notes = models.TextField("notas", blank=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "material gastable"
        verbose_name_plural = "materiales gastables"

    def __str__(self):
        return self.name

    @property
    def stock_status(self):
        if self.quantity_available <= 0:
            return "Agotado"
        if self.minimum_stock and self.quantity_available <= self.minimum_stock:
            return "Bajo"
        return "Disponible"


class ConsumableMovement(TimeStampedModel):
    TYPE_IN = "in"
    TYPE_OUT = "out"
    TYPE_ADJUSTMENT = "adjustment"
    TYPE_CHOICES = [
        (TYPE_IN, "Entrada"),
        (TYPE_OUT, "Salida"),
        (TYPE_ADJUSTMENT, "Ajuste"),
    ]

    item = models.ForeignKey(ConsumableItem, on_delete=models.PROTECT, related_name="movements", verbose_name="material")
    movement_type = models.CharField("tipo", max_length=20, choices=TYPE_CHOICES)
    quantity = models.DecimalField("cantidad", max_digits=10, decimal_places=2)
    date = models.DateField("fecha")
    delivered_to = models.CharField("entregado a", max_length=160, blank=True)
    notes = models.TextField("notas", blank=True)

    class Meta:
        ordering = ["-date", "-id"]
        verbose_name = "movimiento de material gastable"
        verbose_name_plural = "movimientos de material gastable"

    def __str__(self):
        return f"{self.get_movement_type_display()} {self.quantity} {self.item}"

    def quantity_delta(self):
        if self.movement_type == self.TYPE_OUT:
            return -self.quantity
        return self.quantity

    def save(self, *args, **kwargs):
        old_delta = 0
        if self.pk:
            old = ConsumableMovement.objects.select_related("item").get(pk=self.pk)
            old_delta = old.quantity_delta()
        super().save(*args, **kwargs)
        delta = self.quantity_delta() - old_delta
        if delta:
            self.item.quantity_available += delta
            self.item.save(update_fields=["quantity_available", "updated_at"])


class CafeCategory(TimeStampedModel):
    name = models.CharField("nombre", max_length=120, unique=True)
    active = models.BooleanField("activa", default=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "categoria de cafeteria"
        verbose_name_plural = "categorias de cafeteria"

    def __str__(self):
        return self.name


class CafeSupplier(TimeStampedModel):
    name = models.CharField("nombre", max_length=160, unique=True)
    contact_name = models.CharField("persona de contacto", max_length=160, blank=True)
    phone = models.CharField("telefono", max_length=40, blank=True)
    email = models.EmailField("correo electronico", blank=True)
    notes = models.TextField("notas", blank=True)
    active = models.BooleanField("activo", default=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "proveedor de cafeteria"
        verbose_name_plural = "proveedores de cafeteria"

    def __str__(self):
        return self.name


class CafeProduct(TimeStampedModel):
    name = models.CharField("nombre", max_length=160, unique=True)
    category = models.ForeignKey(
        CafeCategory,
        on_delete=models.PROTECT,
        related_name="products",
        verbose_name="categoria",
    )
    unit = models.CharField("unidad", max_length=40, default="unidad")
    base_unit = models.CharField(
        "unidad base",
        max_length=4,
        choices=[("ud", "Unidad")],
        default="ud",
    )
    average_unit_cost = models.DecimalField(
        "costo promedio unitario",
        max_digits=16,
        decimal_places=6,
        default=0,
        validators=[MinValueValidator(0)],
    )
    purchase_price = models.DecimalField(
        "costo unitario",
        max_digits=10,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0)],
    )
    sale_price = models.DecimalField(
        "precio de venta",
        max_digits=10,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0)],
    )
    is_sale_consumable = models.BooleanField(
        "material gastable usado en ventas",
        default=False,
    )
    stock_quantity = models.PositiveIntegerField("existencia", default=0)
    minimum_stock = models.PositiveIntegerField("minimo", default=0)
    active = models.BooleanField("activo", default=True)
    notes = models.TextField("notas", blank=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "producto de cafeteria"
        verbose_name_plural = "productos de cafeteria"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(is_sale_consumable=False) | models.Q(sale_price=0),
                name="cafe_sale_consumable_no_sale_price",
            ),
        ]

    def __str__(self):
        return self.name

    @property
    def inventory_type(self):
        if self.is_sale_consumable:
            return "Material gastable para ventas"
        return "Producto de venta"

    @property
    def stock_status(self):
        if self.stock_quantity == 0:
            return "Agotado"
        if self.minimum_stock and self.stock_quantity <= self.minimum_stock:
            return "Bajo"
        return "Disponible"

    @property
    def is_low_stock(self):
        return self.stock_quantity == 0 or (
            self.minimum_stock > 0 and self.stock_quantity <= self.minimum_stock
        )


class CafeMovement(TimeStampedModel):
    TYPE_PURCHASE = "purchase"
    TYPE_SALE = "sale"
    TYPE_ADJUSTMENT_IN = "adjustment_in"
    TYPE_ADJUSTMENT_OUT = "adjustment_out"
    TYPE_CHOICES = [
        (TYPE_PURCHASE, "Compra"),
        (TYPE_SALE, "Venta"),
        (TYPE_ADJUSTMENT_IN, "Ajuste de entrada"),
        (TYPE_ADJUSTMENT_OUT, "Ajuste de salida"),
    ]

    product = models.ForeignKey(
        CafeProduct,
        on_delete=models.PROTECT,
        related_name="movements",
        verbose_name="producto",
    )
    movement_type = models.CharField("tipo", max_length=20, choices=TYPE_CHOICES)
    quantity = models.PositiveIntegerField("cantidad")
    unit_value = models.DecimalField(
        "valor unitario",
        max_digits=10,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0)],
    )
    date = models.DateField("fecha", default=date.today)
    supplier = models.ForeignKey(
        CafeSupplier,
        on_delete=models.PROTECT,
        related_name="purchases",
        verbose_name="proveedor",
        null=True,
        blank=True,
    )
    reference = models.CharField("referencia o factura", max_length=120, blank=True)
    notes = models.TextField("notas", blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="cafe_movements",
        null=True,
        blank=True,
    )

    class Meta:
        ordering = ["-date", "-id"]
        verbose_name = "movimiento de cafeteria"
        verbose_name_plural = "movimientos de cafeteria"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(quantity__gt=0),
                name="cafe_movement_quantity_positive",
            ),
        ]

    def __str__(self):
        return f"{self.get_movement_type_display()} {self.quantity} {self.product}"

    @property
    def total_value(self):
        return self.unit_value * self.quantity

    def quantity_delta(self):
        if self.movement_type in {self.TYPE_SALE, self.TYPE_ADJUSTMENT_OUT}:
            return -self.quantity
        return self.quantity

    def clean(self):
        super().clean()
        if self.supplier_id and self.movement_type != self.TYPE_PURCHASE:
            raise ValidationError({"supplier": "Solo las compras pueden tener proveedor."})

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Los movimientos registrados no se pueden editar; registra un ajuste.")
        self.full_clean()
        if self.quantity <= 0:
            raise ValidationError({"quantity": "La cantidad debe ser mayor que cero."})

        with transaction.atomic():
            product = CafeProduct.objects.select_for_update().get(pk=self.product_id)
            new_stock = product.stock_quantity + self.quantity_delta()
            if new_stock < 0:
                raise ValidationError({"quantity": "La salida supera las existencias disponibles."})
            product.stock_quantity = new_stock
            product.save(update_fields=["stock_quantity", "updated_at"])
            super().save(*args, **kwargs)


class CafeLocation(TimeStampedModel):
    name = models.CharField("nombre", max_length=100, unique=True)
    active = models.BooleanField("activa", default=True)
    is_default = models.BooleanField("ubicacion inicial", default=False)
    notes = models.TextField("notas", blank=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "ubicacion de cafeteria"
        verbose_name_plural = "ubicaciones de cafeteria"
        constraints = [
            models.UniqueConstraint(
                fields=["is_default"],
                condition=models.Q(is_default=True),
                name="cafe_single_default_location",
            ),
        ]

    def __str__(self):
        return self.name


class CafeStockBalance(TimeStampedModel):
    product = models.ForeignKey(
        CafeProduct,
        on_delete=models.PROTECT,
        related_name="location_balances",
        verbose_name="producto",
    )
    location = models.ForeignKey(
        CafeLocation,
        on_delete=models.PROTECT,
        related_name="stock_balances",
        verbose_name="ubicacion",
    )
    quantity = models.DecimalField(
        "existencia",
        max_digits=16,
        decimal_places=3,
        default=0,
        validators=[MinValueValidator(0)],
    )
    minimum_quantity = models.DecimalField(
        "existencia minima",
        max_digits=16,
        decimal_places=3,
        default=0,
        validators=[MinValueValidator(0)],
    )

    class Meta:
        ordering = ["product__name", "location__name"]
        verbose_name = "existencia por ubicacion"
        verbose_name_plural = "existencias por ubicacion"
        constraints = [
            models.UniqueConstraint(
                fields=["product", "location"],
                name="cafe_unique_product_location",
            ),
            models.CheckConstraint(
                condition=models.Q(quantity__gte=0),
                name="cafe_stock_balance_nonnegative",
            ),
        ]

    def __str__(self):
        return f"{self.product} - {self.location}: {self.quantity} {self.product.base_unit}"


class CafePurchase(TimeStampedModel):
    STATUS_DRAFT = "draft"
    STATUS_POSTED = "posted"
    STATUS_REVERSED = "reversed"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "Borrador"),
        (STATUS_POSTED, "Aplicada"),
        (STATUS_REVERSED, "Revertida"),
    ]

    supplier = models.ForeignKey(
        CafeSupplier,
        on_delete=models.PROTECT,
        related_name="inventory_purchases",
        verbose_name="proveedor",
    )
    location = models.ForeignKey(
        CafeLocation,
        on_delete=models.PROTECT,
        related_name="purchases",
        verbose_name="ubicacion de recepcion",
    )
    date = models.DateField("fecha", default=date.today)
    invoice_number = models.CharField("factura", max_length=120, blank=True)
    status = models.CharField(
        "estado", max_length=10, choices=STATUS_CHOICES, default=STATUS_DRAFT
    )
    total_amount = models.DecimalField(
        "total",
        max_digits=14,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0)],
    )
    notes = models.TextField("notas", blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="cafe_inventory_purchases",
    )
    posted_at = models.DateTimeField("fecha de aplicacion", null=True, blank=True)
    correction_of = models.OneToOneField(
        "self",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="replacement_purchase",
        verbose_name="compra corregida",
    )
    reversal_reason = models.CharField("motivo de reversión", max_length=240, blank=True)
    reversed_at = models.DateTimeField("fecha de reversión", null=True, blank=True)
    reversed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="cafe_purchases_reversed",
        verbose_name="revertida por",
    )

    class Meta:
        ordering = ["-date", "-id"]
        verbose_name = "compra de cafeteria"
        verbose_name_plural = "compras de cafeteria"

    def __str__(self):
        return self.invoice_number or f"Compra #{self.pk or 'nueva'}"

    def save(self, *args, **kwargs):
        if self.pk and CafePurchase.objects.filter(
            pk=self.pk, status__in=[self.STATUS_POSTED, self.STATUS_REVERSED]
        ).exists():
            raise ValidationError("Una compra aplicada o revertida no se puede editar.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if CafePurchase.objects.filter(
            pk=self.pk, status__in=[self.STATUS_POSTED, self.STATUS_REVERSED]
        ).exists():
            raise ValidationError("Una compra aplicada o revertida no se puede eliminar.")
        return super().delete(*args, **kwargs)


class CafePurchaseLine(TimeStampedModel):
    purchase = models.ForeignKey(
        CafePurchase,
        on_delete=models.CASCADE,
        related_name="lines",
        verbose_name="compra",
    )
    product = models.ForeignKey(
        CafeProduct,
        on_delete=models.PROTECT,
        related_name="purchase_lines",
        verbose_name="producto terminado",
    )
    purchase_unit = models.CharField("presentacion de compra", max_length=80)
    package_quantity = models.DecimalField(
        "cantidad de paquetes",
        max_digits=14,
        decimal_places=3,
        validators=[MinValueValidator(Decimal("0.001"))],
    )
    base_units_per_package = models.DecimalField(
        "unidades por paquete",
        max_digits=14,
        decimal_places=3,
        validators=[MinValueValidator(Decimal("0.001"))],
    )
    package_cost = models.DecimalField(
        "costo por paquete",
        max_digits=14,
        decimal_places=2,
        validators=[MinValueValidator(0)],
    )
    received_quantity = models.DecimalField(
        "cantidad recibida en unidad base",
        max_digits=16,
        decimal_places=3,
        default=0,
    )
    unit_cost = models.DecimalField(
        "costo unitario aplicado",
        max_digits=16,
        decimal_places=6,
        default=0,
    )
    average_cost_before = models.DecimalField(
        "costo promedio anterior",
        max_digits=16,
        decimal_places=6,
        null=True,
        blank=True,
    )

    class Meta:
        ordering = ["id"]
        verbose_name = "detalle de compra de cafeteria"
        verbose_name_plural = "detalles de compra de cafeteria"

    def __str__(self):
        return f"{self.product}: {self.package_quantity} {self.purchase_unit}"

    def save(self, *args, **kwargs):
        if self.purchase_id and CafePurchase.objects.filter(
            pk=self.purchase_id,
            status__in=[CafePurchase.STATUS_POSTED, CafePurchase.STATUS_REVERSED],
        ).exists():
            raise ValidationError("No se puede editar el detalle de una compra aplicada o revertida.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if CafePurchase.objects.filter(
            pk=self.purchase_id,
            status__in=[CafePurchase.STATUS_POSTED, CafePurchase.STATUS_REVERSED],
        ).exists():
            raise ValidationError("No se puede eliminar el detalle de una compra aplicada o revertida.")
        return super().delete(*args, **kwargs)


class CafePurchaseCostCorrection(TimeStampedModel):
    purchase = models.ForeignKey(
        CafePurchase,
        on_delete=models.PROTECT,
        related_name="cost_corrections",
    )
    purchase_line = models.OneToOneField(
        CafePurchaseLine,
        on_delete=models.PROTECT,
        related_name="cost_correction",
    )
    cut = models.ForeignKey(
        "CafeInventoryCut",
        on_delete=models.PROTECT,
        related_name="purchase_cost_corrections",
    )
    cut_line = models.OneToOneField(
        "CafeInventoryCutLine",
        on_delete=models.PROTECT,
        related_name="purchase_cost_correction",
    )
    old_package_cost = models.DecimalField(max_digits=14, decimal_places=2)
    new_package_cost = models.DecimalField(max_digits=14, decimal_places=2)
    old_unit_cost = models.DecimalField(max_digits=16, decimal_places=6)
    new_unit_cost = models.DecimalField(max_digits=16, decimal_places=6)
    old_purchase_total = models.DecimalField(max_digits=14, decimal_places=2)
    new_purchase_total = models.DecimalField(max_digits=14, decimal_places=2)
    old_cut_period_cost = models.DecimalField(max_digits=14, decimal_places=2)
    new_cut_period_cost = models.DecimalField(max_digits=14, decimal_places=2)
    reason = models.TextField()
    adjusted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="cafe_purchase_cost_corrections",
    )
    corrected_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-corrected_at", "-pk"]
        verbose_name = "correccion historica de costo de compra"
        verbose_name_plural = "correcciones historicas de costos de compra"

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("La corrección histórica de costo es inmutable.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("La corrección histórica de costo no se puede eliminar.")


class CafeTransfer(TimeStampedModel):
    STATUS_DRAFT = "draft"
    STATUS_POSTED = "posted"
    STATUS_CHOICES = [
        (STATUS_DRAFT, "Borrador"),
        (STATUS_POSTED, "Aplicado"),
    ]

    source = models.ForeignKey(
        CafeLocation,
        on_delete=models.PROTECT,
        related_name="transfers_out",
        verbose_name="ubicacion de origen",
    )
    destination = models.ForeignKey(
        CafeLocation,
        on_delete=models.PROTECT,
        related_name="transfers_in",
        verbose_name="ubicacion de destino",
    )
    date = models.DateField("fecha", default=date.today)
    status = models.CharField(
        "estado", max_length=10, choices=STATUS_CHOICES, default=STATUS_DRAFT
    )
    notes = models.TextField("notas", blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="cafe_inventory_transfers",
    )
    posted_at = models.DateTimeField("fecha de aplicacion", null=True, blank=True)

    class Meta:
        ordering = ["-date", "-id"]
        verbose_name = "traspaso de cafeteria"
        verbose_name_plural = "traspasos de cafeteria"

    def clean(self):
        super().clean()
        if self.source_id and self.source_id == self.destination_id:
            raise ValidationError({"destination": "El origen y el destino deben ser distintos."})

    def save(self, *args, **kwargs):
        if self.pk and CafeTransfer.objects.filter(
            pk=self.pk, status=self.STATUS_POSTED
        ).exists():
            raise ValidationError("Un traspaso aplicado no se puede editar.")
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if CafeTransfer.objects.filter(
            pk=self.pk, status=self.STATUS_POSTED
        ).exists():
            raise ValidationError("Un traspaso aplicado no se puede eliminar.")
        return super().delete(*args, **kwargs)


class CafeTransferLine(TimeStampedModel):
    transfer = models.ForeignKey(
        CafeTransfer,
        on_delete=models.CASCADE,
        related_name="lines",
        verbose_name="traspaso",
    )
    product = models.ForeignKey(
        CafeProduct,
        on_delete=models.PROTECT,
        related_name="transfer_lines",
        verbose_name="producto terminado",
    )
    quantity = models.DecimalField(
        "cantidad",
        max_digits=16,
        decimal_places=3,
        validators=[MinValueValidator(Decimal("0.001"))],
    )

    class Meta:
        ordering = ["id"]
        verbose_name = "detalle de traspaso de cafeteria"
        verbose_name_plural = "detalles de traspaso de cafeteria"

    def save(self, *args, **kwargs):
        if self.transfer_id and CafeTransfer.objects.filter(
            pk=self.transfer_id, status=CafeTransfer.STATUS_POSTED
        ).exists():
            raise ValidationError("No se puede editar el detalle de un traspaso aplicado.")
        super().save(*args, **kwargs)


class CafeInventoryCut(TimeStampedModel):
    PERIOD_SHIFT = "shift"
    PERIOD_DAY = "day"
    PERIOD_WEEK = "week"
    PERIOD_CHOICES = [
        (PERIOD_SHIFT, "Turno"),
        (PERIOD_DAY, "Dia"),
        (PERIOD_WEEK, "Semana"),
    ]
    STATUS_OPEN = "open"
    STATUS_CLOSED = "closed"
    STATUS_CHOICES = [
        (STATUS_OPEN, "Abierto"),
        (STATUS_CLOSED, "Cerrado"),
    ]

    location = models.ForeignKey(
        CafeLocation,
        on_delete=models.PROTECT,
        related_name="inventory_cuts",
        verbose_name="ubicacion",
    )
    period_type = models.CharField(
        "periodo", max_length=8, choices=PERIOD_CHOICES, default=PERIOD_DAY
    )
    label = models.CharField("turno o referencia", max_length=100, blank=True)
    status = models.CharField(
        "estado", max_length=8, choices=STATUS_CHOICES, default=STATUS_OPEN
    )
    opened_at = models.DateTimeField("apertura", default=timezone.now)
    closed_at = models.DateTimeField("cierre", null=True, blank=True)
    opened_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="cafe_cuts_opened",
    )
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="cafe_cuts_closed",
    )
    notes = models.TextField("notas", blank=True)

    class Meta:
        ordering = ["-opened_at", "-id"]
        verbose_name = "corte de inventario de cafeteria"
        verbose_name_plural = "cortes de inventario de cafeteria"
        constraints = [
            models.UniqueConstraint(
                fields=["location"],
                condition=models.Q(status="open"),
                name="cafe_one_open_cut_per_location",
            ),
        ]

    def __str__(self):
        return f"{self.location} - {self.get_period_type_display()} - {self.opened_at:%Y-%m-%d}"

    def save(self, *args, **kwargs):
        if self.pk and CafeInventoryCut.objects.filter(
            pk=self.pk, status=self.STATUS_CLOSED
        ).exists():
            raise ValidationError("Un corte cerrado no se puede editar.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if CafeInventoryCut.objects.filter(
            pk=self.pk, status=self.STATUS_CLOSED
        ).exists():
            raise ValidationError("Un corte cerrado no se puede eliminar.")
        return super().delete(*args, **kwargs)


class CafeInventoryCutLine(TimeStampedModel):
    cut = models.ForeignKey(
        CafeInventoryCut,
        on_delete=models.CASCADE,
        related_name="lines",
        verbose_name="corte",
    )
    product = models.ForeignKey(
        CafeProduct,
        on_delete=models.PROTECT,
        related_name="inventory_cut_lines",
        verbose_name="producto terminado",
    )
    opening_quantity = models.DecimalField(
        "existencia al abrir",
        max_digits=16,
        decimal_places=3,
        default=0,
    )
    purchase_quantity = models.DecimalField(
        "compras del periodo", max_digits=16, decimal_places=3, default=0
    )
    transfer_in_quantity = models.DecimalField(
        "traspasos recibidos", max_digits=16, decimal_places=3, default=0
    )
    transfer_out_quantity = models.DecimalField(
        "traspasos enviados", max_digits=16, decimal_places=3, default=0
    )
    documented_waste_quantity = models.DecimalField(
        "merma documentada", max_digits=16, decimal_places=3, default=0
    )
    adjustment_quantity = models.DecimalField(
        "ajustes auditados", max_digits=16, decimal_places=3, default=0
    )
    physical_quantity = models.DecimalField(
        "existencia final contada",
        max_digits=16,
        decimal_places=3,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
    )
    total_consumption = models.DecimalField(
        "consumo total", max_digits=16, decimal_places=3, default=0
    )
    sales_consumption_quantity = models.DecimalField(
        "uso declarado en ventas", max_digits=16, decimal_places=3, default=0
    )
    unexplained_shortage = models.DecimalField(
        "faltante no justificado", max_digits=16, decimal_places=3, default=0
    )
    unit_cost_snapshot = models.DecimalField(
        "costo unitario al cierre", max_digits=16, decimal_places=6, default=0
    )
    period_cost = models.DecimalField(
        "costo del periodo", max_digits=14, decimal_places=2, default=0
    )

    @property
    def expected_sales_amount(self):
        if self.product.is_sale_consumable or self.unexplained_shortage <= 0:
            return Decimal("0.00")
        margin_per_unit = self.product.sale_price - self.unit_cost_snapshot
        return (
            self.unexplained_shortage * margin_per_unit
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    class Meta:
        ordering = ["product__name"]
        verbose_name = "detalle de corte de cafeteria"
        verbose_name_plural = "detalles de corte de cafeteria"
        constraints = [
            models.UniqueConstraint(
                fields=["cut", "product"],
                name="cafe_unique_product_per_cut",
            ),
        ]

    def save(self, *args, **kwargs):
        if self.cut_id and CafeInventoryCut.objects.filter(
            pk=self.cut_id, status=CafeInventoryCut.STATUS_CLOSED
        ).exists():
            raise ValidationError("No se puede editar el detalle de un corte cerrado.")
        super().save(*args, **kwargs)


class CafeRevenueClosure(TimeStampedModel):
    cut = models.OneToOneField(
        CafeInventoryCut,
        on_delete=models.PROTECT,
        related_name="revenue",
        verbose_name="corte",
    )
    cash_amount = models.DecimalField(
        "ingreso en efectivo", max_digits=14, decimal_places=2, default=0,
        validators=[MinValueValidator(0)],
    )
    card_amount = models.DecimalField(
        "ingreso con tarjeta", max_digits=14, decimal_places=2, default=0,
        validators=[MinValueValidator(0)],
    )
    other_amount = models.DecimalField(
        "otros ingresos", max_digits=14, decimal_places=2, default=0,
        validators=[MinValueValidator(0)],
    )
    notes = models.TextField("notas", blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="cafe_revenue_closures",
    )
    adjustment_amount = models.DecimalField(
        "ajuste al ingreso", max_digits=14, decimal_places=2, default=0,
    )
    adjustment_reason = models.TextField("explicacion del ajuste", blank=True)
    adjusted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="cafe_revenue_adjustments",
    )
    adjusted_at = models.DateTimeField("fecha del ajuste", null=True, blank=True)

    class Meta:
        verbose_name = "ingreso de corte de cafeteria"
        verbose_name_plural = "ingresos de cortes de cafeteria"

    @property
    def total_amount(self):
        return self.cash_amount + self.card_amount + self.other_amount

    def save(self, *args, **kwargs):
        if self.cut_id and CafeInventoryCut.objects.filter(
            pk=self.cut_id, status=CafeInventoryCut.STATUS_CLOSED
        ).exists():
            raise ValidationError("No se pueden editar los ingresos de un corte cerrado.")
        super().save(*args, **kwargs)


class CafeWasteRecord(TimeStampedModel):
    product = models.ForeignKey(
        CafeProduct,
        on_delete=models.PROTECT,
        related_name="waste_records",
        verbose_name="producto terminado",
    )
    location = models.ForeignKey(
        CafeLocation,
        on_delete=models.PROTECT,
        related_name="waste_records",
        verbose_name="ubicacion",
    )
    cut = models.ForeignKey(
        CafeInventoryCut,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="waste_records",
        verbose_name="corte",
    )
    quantity = models.DecimalField(
        "cantidad",
        max_digits=16,
        decimal_places=3,
        validators=[MinValueValidator(Decimal("0.001"))],
    )
    reason = models.CharField("causa", max_length=120)
    notes = models.TextField("notas", blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="cafe_waste_records",
    )

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "merma de cafeteria"
        verbose_name_plural = "mermas de cafeteria"

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Una merma registrada no se puede editar.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Una merma registrada no se puede eliminar.")


class CafeStockAdjustment(TimeStampedModel):
    product = models.ForeignKey(
        CafeProduct,
        on_delete=models.PROTECT,
        related_name="stock_adjustments",
        verbose_name="producto terminado",
    )
    location = models.ForeignKey(
        CafeLocation,
        on_delete=models.PROTECT,
        related_name="stock_adjustments",
        verbose_name="ubicacion",
    )
    cut = models.ForeignKey(
        CafeInventoryCut,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="stock_adjustments",
        verbose_name="corte relacionado",
    )
    quantity_delta = models.DecimalField(
        "variacion de existencia",
        max_digits=16,
        decimal_places=3,
        validators=[MinValueValidator(Decimal("-9999999999999.999"))],
    )
    reason = models.CharField("motivo", max_length=200)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="cafe_stock_adjustments",
    )

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "ajuste auditado de cafeteria"
        verbose_name_plural = "ajustes auditados de cafeteria"
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(quantity_delta=0),
                name="cafe_adjustment_delta_nonzero",
            ),
        ]

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Un ajuste auditado no se puede editar.")
        if self.cut_id and not CafeInventoryCut.objects.filter(
            pk=self.cut_id, status=CafeInventoryCut.STATUS_CLOSED
        ).exists():
            raise ValidationError("El corte relacionado debe estar cerrado.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Un ajuste auditado no se puede eliminar.")


class CafeInventoryMovement(TimeStampedModel):
    TYPE_OPENING = "opening"
    TYPE_PURCHASE = "purchase"
    TYPE_PURCHASE_REVERSAL = "purchase_reversal"
    TYPE_TRANSFER_IN = "transfer_in"
    TYPE_TRANSFER_OUT = "transfer_out"
    TYPE_WASTE = "waste"
    TYPE_SALE_USE = "sale_use"
    TYPE_ADJUSTMENT = "adjustment"
    TYPE_COUNT_ADJUSTMENT = "count_adjustment"
    TYPE_CHOICES = [
        (TYPE_OPENING, "Existencia inicial"),
        (TYPE_PURCHASE, "Compra"),
        (TYPE_PURCHASE_REVERSAL, "Reversión de compra"),
        (TYPE_TRANSFER_IN, "Traspaso recibido"),
        (TYPE_TRANSFER_OUT, "Traspaso enviado"),
        (TYPE_WASTE, "Merma"),
        (TYPE_SALE_USE, "Uso de material gastable en ventas"),
        (TYPE_ADJUSTMENT, "Ajuste auditado"),
        (TYPE_COUNT_ADJUSTMENT, "Ajuste por conteo"),
    ]

    product = models.ForeignKey(
        CafeProduct,
        on_delete=models.PROTECT,
        related_name="inventory_movements",
        verbose_name="producto terminado",
    )
    location = models.ForeignKey(
        CafeLocation,
        on_delete=models.PROTECT,
        related_name="inventory_movements",
        verbose_name="ubicacion",
    )
    movement_type = models.CharField("tipo", max_length=20, choices=TYPE_CHOICES)
    quantity_delta = models.DecimalField("variacion", max_digits=16, decimal_places=3)
    unit_cost = models.DecimalField(
        "costo unitario aplicado",
        max_digits=16,
        decimal_places=6,
        default=0,
        validators=[MinValueValidator(0)],
    )
    effective_date = models.DateField("fecha efectiva", default=date.today)
    purchase_line = models.ForeignKey(
        CafePurchaseLine,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="inventory_movements",
    )
    transfer_line = models.ForeignKey(
        CafeTransferLine,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="inventory_movements",
    )
    waste_record = models.ForeignKey(
        CafeWasteRecord,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="inventory_movements",
    )
    stock_adjustment = models.ForeignKey(
        CafeStockAdjustment,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="inventory_movements",
    )
    cut_line = models.ForeignKey(
        CafeInventoryCutLine,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="inventory_movements",
    )
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="cafe_inventory_movements",
    )
    notes = models.TextField("notas", blank=True)

    class Meta:
        ordering = ["effective_date", "id"]
        verbose_name = "movimiento de inventario de cafeteria"
        verbose_name_plural = "movimientos de inventario de cafeteria"
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(quantity_delta=0),
                name="cafe_inventory_movement_nonzero",
            ),
        ]

    def __str__(self):
        return f"{self.get_movement_type_display()} {self.quantity_delta} {self.product}"

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Un movimiento de inventario no se puede editar.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Un movimiento de inventario no se puede eliminar.")


class Expense(TimeStampedModel):
    PAYMENT_CASH = "cash"
    PAYMENT_TRANSFER = "transfer"
    PAYMENT_CHEQUE = "cheque"
    PAYMENT_CHOICES = [
        (PAYMENT_CASH, "Efectivo"),
        (PAYMENT_TRANSFER, "Transferencia"),
        (PAYMENT_CHEQUE, "Cheque"),
    ]

    date = models.DateField("fecha")
    category = models.CharField("categoria", max_length=120)
    description = models.CharField("descripcion", max_length=240)
    vendor = models.CharField("proveedor", max_length=160, blank=True)
    amount = models.DecimalField("monto", max_digits=12, decimal_places=2)
    payment_method = models.CharField("forma de pago", max_length=20, choices=PAYMENT_CHOICES, default=PAYMENT_CASH)
    cheque_number = models.CharField("numero de cheque", max_length=60, blank=True)
    notes = models.TextField("notas", blank=True)

    class Meta:
        ordering = ["-date", "-id"]
        verbose_name = "gasto"
        verbose_name_plural = "gastos"

    def __str__(self):
        return f"{self.date} - {self.description}"


class Cheque(TimeStampedModel):
    STATUS_PENDING = "pending"
    STATUS_DELIVERED = "delivered"
    STATUS_CLEARED = "cleared"
    STATUS_VOID = "void"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pendiente"),
        (STATUS_DELIVERED, "Entregado"),
        (STATUS_CLEARED, "Cobrado"),
        (STATUS_VOID, "Anulado"),
    ]

    number = models.CharField("numero", max_length=60, unique=True)
    date = models.DateField("fecha")
    payee = models.CharField("beneficiario", max_length=180)
    concept = models.CharField("concepto", max_length=240)
    amount = models.DecimalField("monto", max_digits=12, decimal_places=2)
    status = models.CharField("estado", max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)
    notes = models.TextField("notas", blank=True)

    class Meta:
        ordering = ["-date", "number"]
        verbose_name = "cheque"
        verbose_name_plural = "cheques"

    def __str__(self):
        return f"Cheque {self.number} - {self.payee}"


class BankAccount(TimeStampedModel):
    name = models.CharField("nombre", max_length=160)
    bank_name = models.CharField("banco", max_length=160)
    account_number = models.CharField("numero de cuenta", max_length=80, unique=True)
    account_type = models.CharField("tipo de cuenta", max_length=80, blank=True)
    active = models.BooleanField("activa", default=True)
    notes = models.TextField("notas", blank=True)

    class Meta:
        ordering = ["bank_name", "name"]
        verbose_name = "cuenta bancaria"
        verbose_name_plural = "cuentas bancarias"

    def __str__(self):
        return f"{self.bank_name} - {self.name}"


class BankReconciliation(TimeStampedModel):
    STATUS_OPEN = "open"
    STATUS_CLOSED = "closed"
    STATUS_CHOICES = [
        (STATUS_OPEN, "Abierta"),
        (STATUS_CLOSED, "Cerrada"),
    ]

    bank_account = models.ForeignKey(
        BankAccount,
        on_delete=models.PROTECT,
        related_name="reconciliations",
        verbose_name="cuenta bancaria",
    )
    period = models.CharField("periodo", max_length=20, help_text="Ejemplo: 2025-09")
    statement_balance = models.DecimalField("saldo banco", max_digits=12, decimal_places=2, default=0)
    book_balance = models.DecimalField("saldo libro", max_digits=12, decimal_places=2, default=0)
    deposits_in_transit = models.DecimalField("depositos en transito", max_digits=12, decimal_places=2, default=0)
    outstanding_checks = models.DecimalField("cheques pendientes", max_digits=12, decimal_places=2, default=0)
    bank_charges = models.DecimalField("cargos bancarios", max_digits=12, decimal_places=2, default=0)
    adjustments = models.DecimalField("ajustes", max_digits=12, decimal_places=2, default=0)
    status = models.CharField("estado", max_length=20, choices=STATUS_CHOICES, default=STATUS_OPEN)
    notes = models.TextField("notas", blank=True)

    class Meta:
        ordering = ["-period", "bank_account__bank_name"]
        unique_together = [("bank_account", "period")]
        verbose_name = "conciliacion bancaria"
        verbose_name_plural = "conciliaciones bancarias"

    def __str__(self):
        return f"{self.bank_account} - {self.period}"

    @property
    def adjusted_bank_balance(self):
        return self.statement_balance + self.deposits_in_transit - self.outstanding_checks

    @property
    def adjusted_book_balance(self):
        return self.book_balance - self.bank_charges + self.adjustments

    @property
    def difference(self):
        return self.adjusted_bank_balance - self.adjusted_book_balance


class JournalEntry(TimeStampedModel):
    date = models.DateField("fecha")
    reference = models.CharField("referencia", max_length=80, blank=True)
    description = models.CharField("descripcion", max_length=240)
    debit_account = models.CharField("cuenta debito", max_length=160)
    credit_account = models.CharField("cuenta credito", max_length=160)
    amount = models.DecimalField("monto", max_digits=12, decimal_places=2)
    related_expense = models.ForeignKey(
        Expense,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="journal_entries",
        verbose_name="gasto relacionado",
    )
    related_cheque = models.ForeignKey(
        Cheque,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="journal_entries",
        verbose_name="cheque relacionado",
    )
    notes = models.TextField("notas", blank=True)

    class Meta:
        ordering = ["-date", "-id"]
        verbose_name = "asiento de diario"
        verbose_name_plural = "asientos de diario"

    def __str__(self):
        return f"{self.date} - {self.description}"


class StaffAssignment(TimeStampedModel):
    employee = models.ForeignKey(
        AdministrativeEmployee,
        on_delete=models.CASCADE,
        related_name="staff_assignments",
        verbose_name="empleado",
    )
    area = models.CharField("area", max_length=140)
    role = models.CharField("funcion", max_length=160)
    start_date = models.DateField("desde")
    end_date = models.DateField("hasta", null=True, blank=True)
    active = models.BooleanField("activo", default=True)
    notes = models.TextField("notas", blank=True)

    class Meta:
        ordering = ["employee__last_name", "employee__first_name", "area"]
        verbose_name = "asignacion de personal"
        verbose_name_plural = "asignaciones de personal"

    def __str__(self):
        return f"{self.employee} - {self.area}"


class Address(TimeStampedModel):
    student = models.ForeignKey(
        Student,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="addresses",
        verbose_name="estudiante",
    )
    teacher = models.ForeignKey(
        Teacher,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="addresses",
        verbose_name="docente",
    )
    administrative_employee = models.ForeignKey(
        AdministrativeEmployee,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="addresses",
        verbose_name="empleado administrativo",
    )
    address_type = models.ForeignKey(
        AddressType,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="addresses",
        verbose_name="tipo",
    )
    province = models.ForeignKey(Province, on_delete=models.SET_NULL, null=True, blank=True, related_name="addresses")
    city = models.ForeignKey(City, on_delete=models.SET_NULL, null=True, blank=True, related_name="addresses")
    sector = models.ForeignKey(Sector, on_delete=models.SET_NULL, null=True, blank=True, related_name="addresses")
    street = models.CharField("calle", max_length=180)
    number = models.CharField("numero", max_length=40)
    apartment = models.CharField("apartamento", max_length=60, blank=True)
    longitude = models.CharField("longitud", max_length=80, blank=True)
    latitude = models.CharField("latitud", max_length=80, blank=True)

    class Meta:
        ordering = ["street", "number"]
        verbose_name = "direccion"
        verbose_name_plural = "direcciones"

    def __str__(self):
        return f"{self.street} {self.number}".strip()


class Phone(TimeStampedModel):
    student = models.ForeignKey(Student, on_delete=models.CASCADE, null=True, blank=True, related_name="phones")
    teacher = models.ForeignKey(Teacher, on_delete=models.CASCADE, null=True, blank=True, related_name="phones")
    administrative_employee = models.ForeignKey(
        AdministrativeEmployee,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="phones",
    )
    phone_type = models.ForeignKey(PhoneType, on_delete=models.SET_NULL, null=True, blank=True, related_name="phones")
    number = models.CharField("numero", max_length=40)

    class Meta:
        ordering = ["number"]
        verbose_name = "telefono"
        verbose_name_plural = "telefonos"

    def __str__(self):
        return self.number


class Contact(TimeStampedModel):
    student = models.ForeignKey(Student, on_delete=models.CASCADE, null=True, blank=True, related_name="contacts")
    teacher = models.ForeignKey(Teacher, on_delete=models.CASCADE, null=True, blank=True, related_name="contacts")
    first_name = models.CharField("nombre", max_length=120)
    last_name = models.CharField("apellido", max_length=120)
    phone = models.CharField("telefono", max_length=40)
    address = models.CharField("direccion", max_length=240, blank=True)
    contact_type = models.ForeignKey(
        ContactType,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="contacts",
        verbose_name="tipo",
    )

    class Meta:
        ordering = ["last_name", "first_name"]
        verbose_name = "contacto"
        verbose_name_plural = "contactos"

    def __str__(self):
        return f"{self.first_name} {self.last_name}".strip()


class Competency(TimeStampedModel):
    description = models.CharField("descripcion", max_length=240, unique=True)

    class Meta:
        ordering = ["description"]
        verbose_name = "competencia"
        verbose_name_plural = "competencias"

    def __str__(self):
        return self.description


class SubjectCompetency(TimeStampedModel):
    subject = models.ForeignKey(Subject, on_delete=models.CASCADE, related_name="subject_competencies")
    competency = models.ForeignKey(Competency, on_delete=models.PROTECT, related_name="subject_competencies")

    class Meta:
        ordering = ["subject__name", "competency__description"]
        unique_together = [("subject", "competency")]
        verbose_name = "competencia por asignatura"
        verbose_name_plural = "competencias por asignatura"

    def __str__(self):
        return f"{self.subject} - {self.competency}"


class Enrollment(TimeStampedModel):
    student = models.ForeignKey(
        Student,
        on_delete=models.CASCADE,
        related_name="enrollments",
        verbose_name="estudiante",
    )
    course = models.ForeignKey(
        Course,
        on_delete=models.PROTECT,
        related_name="enrollments",
        verbose_name="curso",
    )
    section = models.ForeignKey(
        Section,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="enrollments",
        verbose_name="seccion",
    )
    school_year = models.CharField("ano escolar", max_length=20)
    active = models.BooleanField("activa", default=True)
    list_order = models.PositiveIntegerField("orden manual de lista", null=True, blank=True)

    class Meta:
        ordering = ["-school_year", "course__name", "section__name", "student__last_name"]
        unique_together = [("student", "course", "school_year")]
        verbose_name = "inscripcion"
        verbose_name_plural = "inscripciones"

    def __str__(self):
        group = self.section or self.course
        return f"{self.student} - {group} ({self.school_year})"

    def clean(self):
        if self.section_id and self.course_id and self.section.course_id != self.course_id:
            raise ValidationError("La seccion debe pertenecer al curso seleccionado.")


class Attendance(TimeStampedModel):
    PRESENT = "present"
    ABSENT = "absent"
    LATE = "late"
    EXCUSED = "excused"
    STATUS_CHOICES = [
        (PRESENT, "Presente"),
        (ABSENT, "Ausente"),
        (LATE, "Tarde"),
        (EXCUSED, "Excusa"),
    ]

    enrollment = models.ForeignKey(
        Enrollment,
        on_delete=models.CASCADE,
        related_name="attendances",
        verbose_name="inscripcion",
    )
    date = models.DateField("fecha")
    status = models.CharField("estado", max_length=12, choices=STATUS_CHOICES, default=PRESENT)
    note = models.CharField("nota", max_length=160, blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recorded_attendances",
        verbose_name="registrado por",
    )

    class Meta:
        ordering = ["-date", "enrollment__student__last_name", "enrollment__student__first_name"]
        unique_together = [("enrollment", "date")]
        verbose_name = "asistencia"
        verbose_name_plural = "asistencias"

    def __str__(self):
        return f"{self.enrollment.student} - {self.date} - {self.get_status_display()}"


class GuidanceCase(TimeStampedModel):
    TYPE_INCIDENT = "incident"
    TYPE_SUPPORT = "support"
    TYPE_REFERRAL = "referral"
    TYPE_FAMILY = "family"
    TYPE_CHOICES = [
        (TYPE_INCIDENT, "Incidencia"),
        (TYPE_SUPPORT, "Caso de apoyo"),
        (TYPE_REFERRAL, "Referimiento"),
        (TYPE_FAMILY, "Situacion familiar"),
    ]

    PRIORITY_LOW = "low"
    PRIORITY_MEDIUM = "medium"
    PRIORITY_HIGH = "high"
    PRIORITY_URGENT = "urgent"
    PRIORITY_CHOICES = [
        (PRIORITY_LOW, "Baja"),
        (PRIORITY_MEDIUM, "Media"),
        (PRIORITY_HIGH, "Alta"),
        (PRIORITY_URGENT, "Urgente"),
    ]

    STATUS_OPEN = "open"
    STATUS_IN_PROGRESS = "in_progress"
    STATUS_CLOSED = "closed"
    STATUS_CHOICES = [
        (STATUS_OPEN, "Abierto"),
        (STATUS_IN_PROGRESS, "En proceso"),
        (STATUS_CLOSED, "Cerrado"),
    ]

    case_number = models.CharField("numero de caso", max_length=40, unique=True)
    section = models.ForeignKey(
        Section,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="guidance_cases",
        verbose_name="grado o seccion",
    )
    student = models.ForeignKey(
        Student,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="guidance_cases",
        verbose_name="estudiante",
    )
    case_type = models.CharField("tipo", max_length=20, choices=TYPE_CHOICES, default=TYPE_INCIDENT)
    priority = models.CharField("prioridad", max_length=20, choices=PRIORITY_CHOICES, default=PRIORITY_MEDIUM)
    status = models.CharField("estado", max_length=20, choices=STATUS_CHOICES, default=STATUS_OPEN)
    opened_at = models.DateField("fecha de apertura")
    reported_by = models.CharField("reportado por", max_length=160, blank=True)
    referred_by_teacher = models.ForeignKey(
        Teacher,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="referred_guidance_cases",
        verbose_name="docente que refiere",
    )
    assigned_to = models.ForeignKey(
        Teacher,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assigned_guidance_cases",
        verbose_name="orientador o psicologo responsable",
    )
    summary = models.TextField("descripcion del caso")
    initial_actions = models.TextField("acciones iniciales", blank=True)
    confidential = models.BooleanField("confidencial", default=True)
    closed_at = models.DateField("fecha de cierre", null=True, blank=True)
    closing_notes = models.TextField("notas de cierre", blank=True)

    class Meta:
        ordering = ["-opened_at", "-id"]
        verbose_name = "caso de orientacion"
        verbose_name_plural = "casos de orientacion"

    def __str__(self):
        return f"{self.case_number} - {self.student or 'Sin estudiante asignado'}"


class GuidanceFollowUp(TimeStampedModel):
    TYPE_INTERVIEW = "interview"
    TYPE_CALL = "call"
    TYPE_MEETING = "meeting"
    TYPE_HOME_VISIT = "home_visit"
    TYPE_REFERRAL = "referral"
    TYPE_OBSERVATION = "observation"
    TYPE_CHOICES = [
        (TYPE_INTERVIEW, "Entrevista"),
        (TYPE_CALL, "Llamada"),
        (TYPE_MEETING, "Reunion"),
        (TYPE_HOME_VISIT, "Visita domiciliaria"),
        (TYPE_REFERRAL, "Referimiento"),
        (TYPE_OBSERVATION, "Observacion"),
    ]

    guidance_case = models.ForeignKey(GuidanceCase, on_delete=models.CASCADE, related_name="followups", verbose_name="caso")
    date = models.DateField("fecha")
    intervention_type = models.CharField("tipo de seguimiento", max_length=20, choices=TYPE_CHOICES)
    attended_by = models.ForeignKey(
        Teacher,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="guidance_followups",
        verbose_name="atendido por",
    )
    participants = models.CharField("participantes", max_length=240, blank=True)
    notes = models.TextField("notas")
    evidence_file = models.FileField("evidencia", upload_to="guidance/evidence/", blank=True)
    next_steps = models.TextField("proximos pasos", blank=True)
    next_date = models.DateField("proxima fecha", null=True, blank=True)

    class Meta:
        ordering = ["-date", "-id"]
        verbose_name = "seguimiento de orientacion"
        verbose_name_plural = "seguimientos de orientacion"

    def __str__(self):
        return f"{self.guidance_case} - {self.date}"


class Grade(TimeStampedModel):
    enrollment = models.ForeignKey(
        Enrollment,
        on_delete=models.CASCADE,
        related_name="grades",
        verbose_name="inscripcion",
    )
    subject = models.ForeignKey(
        Subject,
        on_delete=models.PROTECT,
        related_name="grades",
        verbose_name="asignatura",
    )
    subject_competency = models.ForeignKey(
        SubjectCompetency,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="grades",
        verbose_name="competencia",
    )
    period_1 = models.DecimalField("p1", max_digits=5, decimal_places=2, null=True, blank=True)
    period_2 = models.DecimalField("p2", max_digits=5, decimal_places=2, null=True, blank=True)
    period_3 = models.DecimalField("p3", max_digits=5, decimal_places=2, null=True, blank=True)
    period_4 = models.DecimalField("p4", max_digits=5, decimal_places=2, null=True, blank=True)
    recovery_1 = models.DecimalField("recuperacion p1", max_digits=5, decimal_places=2, null=True, blank=True)
    recovery_2 = models.DecimalField("recuperacion p2", max_digits=5, decimal_places=2, null=True, blank=True)
    recovery_3 = models.DecimalField("recuperacion p3", max_digits=5, decimal_places=2, null=True, blank=True)
    recovery_4 = models.DecimalField("recuperacion p4", max_digits=5, decimal_places=2, null=True, blank=True)

    class Meta:
        ordering = ["enrollment", "subject__name"]
        unique_together = [("enrollment", "subject", "subject_competency")]
        verbose_name = "calificacion"
        verbose_name_plural = "calificaciones"

    @property
    def effective_periods(self):
        def apply_recovery(period, recovery):
            if period is not None and period < 70 and recovery is not None:
                return recovery
            return period

        return [
            apply_recovery(self.period_1, self.recovery_1),
            apply_recovery(self.period_2, self.recovery_2),
            apply_recovery(self.period_3, self.recovery_3),
            apply_recovery(self.period_4, self.recovery_4),
        ]

    @property
    def average(self):
        values = self.effective_periods
        valid_values = [value for value in values if value is not None]
        if not valid_values:
            return None
        return sum(valid_values) / len(valid_values)

    def __str__(self):
        return f"{self.enrollment.student} - {self.subject}"


class GradeCompletion(TimeStampedModel):
    enrollment = models.ForeignKey(
        Enrollment,
        on_delete=models.CASCADE,
        related_name="grade_completions",
        verbose_name="inscripcion",
    )
    subject = models.ForeignKey(
        Subject,
        on_delete=models.PROTECT,
        related_name="grade_completions",
        verbose_name="asignatura",
    )
    cf = models.DecimalField("cf", max_digits=5, decimal_places=2, null=True, blank=True)
    cf_50 = models.DecimalField("50% cf", max_digits=5, decimal_places=2, null=True, blank=True)
    cef = models.DecimalField("cef", max_digits=5, decimal_places=2, null=True, blank=True)
    cef_50 = models.DecimalField("50% cef", max_digits=5, decimal_places=2, null=True, blank=True)
    ccf = models.DecimalField("ccf", max_digits=5, decimal_places=2, null=True, blank=True)
    ccf_30 = models.DecimalField("30% ccf", max_digits=5, decimal_places=2, null=True, blank=True)
    ceex = models.DecimalField("ceex", max_digits=5, decimal_places=2, null=True, blank=True)
    ceex_70 = models.DecimalField("70% ceex", max_digits=5, decimal_places=2, null=True, blank=True)
    cexf = models.DecimalField("cexf", max_digits=5, decimal_places=2, null=True, blank=True)
    special_cf = models.DecimalField("cf especial", max_digits=5, decimal_places=2, null=True, blank=True)
    special_ce = models.DecimalField("ce especial", max_digits=5, decimal_places=2, null=True, blank=True)
    approved = models.CharField("aprobado", max_length=1, blank=True)
    reproved = models.CharField("reprobado", max_length=1, blank=True)

    class Meta:
        ordering = ["enrollment", "subject__name"]
        unique_together = [("enrollment", "subject")]
        verbose_name = "evaluacion completiva"
        verbose_name_plural = "evaluaciones completivas"

    def __str__(self):
        return f"{self.enrollment.student} - {self.subject}"


class CurriculumInstitution(TimeStampedModel):
    description = models.CharField("descripcion", max_length=160, unique=True)
    deleted = models.BooleanField("eliminado", default=False)

    class Meta:
        ordering = ["description"]
        verbose_name = "institucion de curriculum"
        verbose_name_plural = "instituciones de curriculum"

    def __str__(self):
        return self.description


class CurriculumType(TimeStampedModel):
    description = models.CharField("descripcion", max_length=160, unique=True)

    class Meta:
        ordering = ["description"]
        verbose_name = "tipo de curriculum"
        verbose_name_plural = "tipos de curriculum"

    def __str__(self):
        return self.description


class Curriculum(TimeStampedModel):
    teacher = models.ForeignKey(Teacher, on_delete=models.CASCADE, null=True, blank=True, related_name="curricula")
    administrative_employee = models.ForeignKey(
        AdministrativeEmployee,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="curricula",
    )
    folder = models.CharField("carpeta", max_length=240, blank=True)

    class Meta:
        verbose_name = "curriculum"
        verbose_name_plural = "curricula"

    def __str__(self):
        owner = self.teacher or self.administrative_employee
        return f"Curriculum de {owner}" if owner else f"Curriculum {self.pk}"


class CurriculumDetail(TimeStampedModel):
    curriculum = models.ForeignKey(Curriculum, on_delete=models.CASCADE, related_name="details")
    description = models.CharField("descripcion", max_length=240)
    date = models.DateField("fecha", null=True, blank=True)
    institution = models.ForeignKey(
        CurriculumInstitution,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="curriculum_details",
    )
    curriculum_type = models.ForeignKey(
        CurriculumType,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="curriculum_details",
    )
    file_url = models.CharField("archivo", max_length=300, blank=True)
    deleted = models.BooleanField("eliminado", default=False)

    class Meta:
        ordering = ["-date", "description"]
        verbose_name = "detalle de curriculum"
        verbose_name_plural = "detalles de curriculum"

    def __str__(self):
        return self.description
