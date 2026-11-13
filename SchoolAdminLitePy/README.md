# SchoolAdminLitePy

Sistema escolar liviano inspirado en `SchoolControlApp`, reescrito en Python con Django.

## Objetivo

Mantener una base simple y lista para servidor Linux:

- Django como framework principal.
- PostgreSQL en contenedor.
- SQLite opcional para desarrollo local rapido.
- Bootstrap ligero para la interfaz.
- Gunicorn + Nginx en Docker para despliegue.

## Estructura

```text
SchoolAdminLitePy/
  manage.py
  requirements.txt
  Dockerfile
  docker-compose.yml
  .env.example
  .env.docker.example
  schooladminlite/
  apps/
    core/
      models.py
      admin.py
      views.py
      urls.py
  docker/
    entrypoint.sh
    nginx/
  templates/
  static/
```

## Uso con Docker

Este es el flujo recomendado para desarrollo y despliegue.

```bash
cd SchoolAdminLitePy
cp .env.docker.example .env
docker compose up --build
```

La aplicacion queda disponible en:

```text
http://localhost:8025
```

Crear usuario administrador:

```bash
docker compose exec web python manage.py createsuperuser
```

Detener los contenedores:

```bash
docker compose down
```

Detener y borrar tambien la base de datos local:

```bash
docker compose down -v
```

Este comando elimina todos los volumenes, incluido `backup_data`; copia los respaldos fuera de Docker antes de ejecutarlo.

### Respaldos locales

Un usuario administrador puede abrir **Sistema > Respaldos**, conectar la cuenta institucional de OneDrive y solicitar una copia. Celery ejecuta la solicitud en segundo plano y la página muestra su estado. Se conserva la base de datos junto con los archivos de `media`; el contenido y el manifiesto se cifran con Fernet y los archivos se dividen en partes de hasta 64 MB por defecto. En PostgreSQL se usa `pg_dump` en formato de directorio y, en SQLite, se crea una copia temporal que luego se divide.

En Docker, el worker comparte los archivos `media` y el volumen `backup_data`, montado en `/app/backups`. `BACKUP_CHUNK_SIZE_MB` permite cambiar el limite de cada parte. La copia SQLite requiere espacio temporal adicional aproximadamente igual al tamano de la base de datos. La base de datos y `media` se copian por separado; evita modificar archivos multimedia mientras el respaldo esta en curso.

En una instalacion local, Redis debe estar activo en `CELERY_BROKER_URL` y un trabajador Celery debe estar ejecutandose para procesar las solicitudes:

```powershell
docker compose up -d redis
celery -A schooladminlite worker --loglevel=info --pool=solo
```

#### Configurar OneDrive institucional

1. En Microsoft Entra, registra una aplicacion de una sola organizacion con plataforma **Web**. El URI de redireccionamiento debe coincidir exactamente con el que ingresaras en la pagina de configuracion; por ejemplo `https://schooladmin.example.org/sistema/respaldos/onedrive/callback/`.
2. Agrega permisos **delegados** de Microsoft Graph `Files.ReadWrite` y `User.Read`; concede el consentimiento de administrador si la politica de la organizacion lo requiere.
3. Genera dos claves diferentes y guardalas fuera del repositorio:

   ```powershell
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```

   Asigna una a `BACKUP_ENCRYPTION_KEY` y otra a `ONEDRIVE_TOKEN_ENCRYPTION_KEY` en `.env`. La segunda cifra el secreto de Microsoft y los tokens OAuth guardados en la base de datos. Restringe el acceso al archivo `.env` y conserva ambas claves en un gestor seguro fuera del servidor. Sin la primera no se restauran las copias; sin la segunda hay que volver a introducir el secreto y autorizar de nuevo OneDrive.

4. Crea un secreto de cliente en Microsoft Entra y aplica la configuracion de base de datos iniciando los servicios:

   ```powershell
   docker compose up -d --build
   ```

5. Desde **Sistema > Respaldos > Configurar credenciales Microsoft**, un administrador ingresa el ID de aplicacion, el ID de directorio, el secreto de cliente, el URI de redireccionamiento y la carpeta de respaldo. El secreto se cifra antes de guardarse y no vuelve a mostrarse; dejar vacio el campo conserva el secreto actual. Luego, desde **Sistema > Respaldos**, autoriza el OneDrive institucional mediante el inicio de sesion Microsoft. Cada respaldo nuevo se guarda cifrado localmente y sus archivos se transfieren a la carpeta configurada bajo `ONEDRIVE_BACKUP_FOLDER` mediante sesiones reanudables de Microsoft Graph. El manifiesto cifrado se carga al final; si no aparece, la copia en OneDrive se considera incompleta.

Los valores `ONEDRIVE_CLIENT_ID`, `ONEDRIVE_CLIENT_SECRET`, `ONEDRIVE_TENANT_ID` y `ONEDRIVE_REDIRECT_URI` en `.env` se mantienen como alternativa para instalaciones existentes, pero al guardar la configuracion desde la pagina se usan los valores cifrados de la base de datos. Usa HTTPS en servidores accesibles por la red.

#### Restaurar una copia

La restauracion requiere detener **todos** los procesos de la aplicacion para evitar escrituras concurrentes. El comando exige escribir dos veces el nombre exacto de la copia, valida hashes e integridad y crea un respaldo previo cifrado antes de cambiar datos.

En Docker/PostgreSQL, deja la base de datos activa, detiene web y Celery, y ejecuta:

```powershell
docker compose stop web celery-worker
docker compose run --rm --no-deps --entrypoint python web manage.py restore_local_backup 20261102T141500Z-a1b2c3d4 --confirm 20261102T141500Z-a1b2c3d4
docker compose start web celery-worker
```

Agrega `--onedrive` para descargar primero el respaldo desde OneDrive:

```powershell
docker compose run --rm --no-deps --entrypoint python web manage.py restore_local_backup 20261102T141500Z-a1b2c3d4 --confirm 20261102T141500Z-a1b2c3d4 --onedrive
```

En instalacion local, detén el servidor Django y Celery antes de ejecutar `python manage.py restore_local_backup NOMBRE --confirm NOMBRE`. Para una base PostgreSQL fuera de Docker, `pg_dump` y `pg_restore` version 16 deben estar instalados en el `PATH`.

No cambies ni pierdas las claves de cifrado. Los respaldos anteriores, generados antes de introducir cifrado, pueden restaurarse localmente, pero no se pueden subir a OneDrive.

## Docker con Nginx

Para levantar app, PostgreSQL y Nginx:

```bash
docker compose --profile production up --build
```

La aplicacion queda disponible en:

```text
http://localhost:8026
```

## Instalacion local

```bash
cd SchoolAdminLitePy
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

En Windows PowerShell:

```powershell
cd SchoolAdminLitePy
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

## Modulos iniciales

- Provincias, ciudades y sectores.
- Nacionalidades y lugares de nacimiento.
- Cursos.
- Asignaturas.
- Competencias por asignatura.
- Estudiantes.
- Docentes.
- Empleados administrativos.
- Direcciones, telefonos y contactos.
- Inscripciones.
- Calificaciones.
- Curriculum de docentes y empleados.
- Recursos del módulo Horarios: bloques lectivos, aulas y disponibilidad docente/de sección.

El módulo Horarios toma cursos, secciones, asignaturas y docentes de Administración académica. Antes de generar un horario, asigna un docente activo a cada asignatura con horas semanales, configura bloques y aulas en **Horarios > Recursos de horarios** y usa allí la sincronización para crear los perfiles de horario vinculados. Los perfiles de secciones y docentes son derivados; su disponibilidad y carga se editan desde Recursos de horarios.

La estructura toma como referencia las clases del proyecto `.NET`, pero con estas mejoras:

- Campos personales comunes reutilizados para estudiantes, docentes y empleados.
- Direcciones, telefonos y contactos relacionados directamente con la persona correspondiente.
- Calificaciones vinculadas a inscripcion, asignatura y opcionalmente competencia.
- Catalogos separados para tipos de direccion, telefono, contacto, empleado y curriculum.

## Produccion Linux

Variables recomendadas:

```bash
DJANGO_SECRET_KEY=...
DJANGO_DEBUG=False
DJANGO_ALLOWED_HOSTS=midominio.com,www.midominio.com
DATABASE_URL=postgres://usuario:clave@localhost:5432/school_admin_lite
```

Con Docker, el despliegue minimo en Linux es:

```bash
cp .env.docker.example .env
nano .env
docker compose --profile production up -d --build
```

El contenedor `web` ejecuta automaticamente:

- Migraciones de base de datos.
- Recoleccion de archivos estaticos.
- Gunicorn como servidor de aplicacion.

### Dominio interno del servidor de produccion

El servidor de produccion acepta `schooladmin.centro.internal` y lo enruta a esta aplicacion mediante Nginx. Para abrirlo desde otros equipos, crea un registro DNS interno que apunte a `192.168.60.3` o agrega esta entrada al archivo `hosts` de cada cliente:

```text
192.168.60.3 schooladmin.centro.internal
```

El acceso sigue sujeto a las reglas de red configuradas en Nginx.
