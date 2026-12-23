from functools import cached_property

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.db import models
from django.db.models.functions import Lower

from .fields import EncryptedTextField


class Role(models.TextChoices):
    """Roles funcionales (DBML `role_enum`). Multi-rol: una persona puede tener
    varios (p. ej. supervisor que además conduce)."""

    ADMIN = "admin", "Administrador"
    SUPERVISOR = "supervisor", "Supervisor"
    DRIVER = "driver", "Conductor"
    # Solo LECTURA sobre toda la flota en el front de gestión (prevención de
    # riesgos): no escribe, no ve personas ni Ajustes. NO es gestión
    # (`is_management` no lo incluye): se compone aparte con `HseReadOnly`.
    HSE = "hse", "HSE"


class LicenseType(models.TextChoices):
    """Tipo de permiso de conducir (HU-2.6)."""

    B = "B", "B (turismos)"
    C1 = "C1", "C1"
    C = "C", "C (camiones)"
    CE = "C+E", "C+E (camión con remolque)"
    D1 = "D1", "D1"
    D = "D", "D (autobuses)"


class User(AbstractUser):
    """Persona del sistema de flota (mapea la tabla `drivers` del DBML).

    Toda persona —administrador, supervisor o conductor— es un usuario que puede
    iniciar sesión. `AbstractUser` ya aporta `first_name`/`last_name` (=`name`) y
    `email`; aquí solo se añade `fuel_card`. Los roles NO son un campo único: van
    en `UserRole` (relación 1-a-N), de modo que un usuario puede acumular varios.
    """

    fuel_card = models.BooleanField(
        "Tarjeta de combustible",
        default=False,
        help_text="¿La persona dispone de tarjeta de combustible?",
    )
    phone = models.CharField("Teléfono", max_length=30, blank=True)
    license_type = models.CharField(
        "Tipo de permiso", max_length=5, choices=LicenseType.choices, blank=True
    )
    # Lo escribe SOLO el login con Google (`GoogleLoginView`). No es decorativo:
    # es lo que autoriza a subir sus documentos a Drive con la cuenta de
    # servicio (`fleet/services/archiver.py`). Quien entra con usuario y clave
    # —o con el dev-login— no la tiene, y sus documentos quedan pendientes.
    last_google_login = models.DateTimeField(
        "Última entrada con Google",
        null=True,
        blank=True,
        help_text="Cuándo entró por última vez con su cuenta de Google.",
    )

    class Meta(AbstractUser.Meta):
        constraints = [
            # A5: el email es CLAVE DE IDENTIDAD en tres caminos —login por
            # email, login con Google y resolución del solicitante de Jira—, y
            # los tres resuelven con `filter(email__iexact=…).first()`. Sin
            # unicidad, dos cuentas con el mismo email hacían que se entrara en
            # una arbitraria (la de menor pk), con roles posiblemente distintos.
            #
            # Constraint PARCIAL y case-insensitive: el email sigue siendo
            # opcional (varios usuarios pueden no tener ninguno, `""`), pero si
            # está, es único ignorando mayúsculas.
            models.UniqueConstraint(
                Lower("email"),
                condition=~models.Q(email=""),
                name="unique_user_email_ci",
            )
        ]

    # --- Roles ------------------------------------------------------------
    @cached_property
    def role_values(self) -> set[str]:
        """Conjunto de roles del usuario. Un superusuario de Django es admin y
        HSE: la pantalla `/hse` también es suya aunque no tenga la fila de rol
        (HSE solo SUMA lectura, y un admin ya lee toda la flota).

        Cacheado por instancia (`cached_property`): `is_admin`/`is_management`… se
        consultan muchas veces por request (permisos + serializers) y así hacen
        UNA query en lugar de N. El instance de `request.user` vive lo que dura la
        petición; si se cambian los roles del usuario en memoria, refrescar la
        instancia (o borrar `role_values` del `__dict__`) para recomputar.
        """
        values = set(self.roles.values_list("role", flat=True))
        if self.is_superuser:
            values.update((Role.ADMIN, Role.HSE))
        return values

    def has_role(self, role: str) -> bool:
        return role in self.role_values

    @property
    def is_admin(self) -> bool:
        return Role.ADMIN in self.role_values

    @property
    def is_supervisor(self) -> bool:
        return Role.SUPERVISOR in self.role_values

    @property
    def is_driver(self) -> bool:
        return Role.DRIVER in self.role_values

    @property
    def is_hse(self) -> bool:
        """Lectura de toda la flota (HSE). Se suma a los demás roles: un
        conductor con HSE opera su coche y lee el resto."""
        return Role.HSE in self.role_values

    @property
    def is_management(self) -> bool:
        """Acceso al front de gestión (VPN): administrador o supervisor.

        HSE NO cuenta: entra en gestión, pero solo a leer, y eso lo decide
        `HseReadOnly` endpoint a endpoint, no esta propiedad (que abre también
        `/auth/drivers/`, las bandejas y las escrituras del supervisor).
        """
        return bool(self.role_values & {Role.ADMIN, Role.SUPERVISOR})


class UserRole(models.Model):
    """Rol asignado a un usuario (DBML `driver_roles`). Único por (usuario, rol)."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="roles")
    role = models.CharField(max_length=20, choices=Role.choices)

    class Meta:
        unique_together = [("user", "role")]
        verbose_name = "rol de usuario"
        verbose_name_plural = "roles de usuario"

    def __str__(self) -> str:
        return f"{self.user} · {self.get_role_display()}"


class GoogleCredential(models.Model):
    """Credenciales OAuth de Google de un usuario (Fase A3: Drive/Picker).

    Se rellena tras el consentimiento OAuth (`/api/v1/google/oauth/…`). El
    `refresh_token` permite pedir nuevos `access_token` sin que el usuario
    vuelva a consentir. 1:1 con el usuario; los tokens se cifran en reposo
    (`EncryptedTextField`).
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="google_credential",
    )
    refresh_token = EncryptedTextField(blank=True, default="")
    access_token = EncryptedTextField(blank=True, default="")
    token_expiry = models.DateTimeField(null=True, blank=True)
    scopes = models.TextField(blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "credencial de Google"
        verbose_name_plural = "credenciales de Google"

    def __str__(self) -> str:
        return f"GoogleCredential({self.user})"


class PushSubscription(models.Model):
    """Suscripción Web Push de un dispositivo (M8).

    Un usuario puede tener varias (móvil + tablet…). El `endpoint` la
    identifica de forma única; las claves `p256dh`/`auth` cifran el payload
    extremo a extremo (protocolo Web Push). Las suscripciones muertas
    (404/410 del push service) se podan al enviar.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="push_subscriptions",
    )
    endpoint = models.URLField("Endpoint", max_length=500, unique=True)
    p256dh = models.CharField("Clave p256dh", max_length=255)
    auth = models.CharField("Clave auth", max_length=255)
    user_agent = models.CharField("User-Agent", max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "suscripción push"
        verbose_name_plural = "suscripciones push"

    def __str__(self) -> str:
        return f"PushSubscription({self.user}, …{self.endpoint[-24:]})"


class UserSession(models.Model):
    """La sesión de Django que tiene abierta cada persona: UNA por usuario.

    Django no sabe de quién es cada fila de `django_session` sin descifrarla,
    así que aquí se apunta `usuario → clave de sesión` al entrar (señal
    `user_logged_in`, por cualquier vía: contraseña, Google, SAML, admin). Al
    iniciar sesión se cierran las demás sesiones de ESA persona y se deja solo
    la que está entrando (`accounts.sessions`): dos puestos con la misma cuenta
    acababan pisándose la ficha (bloqueo optimista) y dejando sesiones
    olvidadas abiertas. Al salir, o cuando la sesión caduca por el tope
    absoluto, la fila se borra; las de sesiones que expiraron en silencio se
    limpian en el siguiente inicio de sesión de esa persona.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="open_sessions",
    )
    session_key = models.CharField("Clave de sesión", max_length=40, unique=True)
    user_agent = models.CharField("User-Agent", max_length=255, blank=True, default="")
    created_at = models.DateTimeField("Inicio de sesión", auto_now_add=True)

    class Meta:
        verbose_name = "sesión abierta"
        verbose_name_plural = "sesiones abiertas"

    def __str__(self) -> str:
        return f"UserSession({self.user}, …{self.session_key[-6:]})"
