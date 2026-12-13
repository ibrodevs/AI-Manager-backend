"""Account verification and TOTP primitives; providers are opt-in."""
from datetime import timedelta
import re
import secrets

import pyotp
from cryptography.fernet import InvalidToken
from django.conf import settings
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import connection
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.utils.module_loading import import_string
from rest_framework.exceptions import APIException, PermissionDenied, Throttled, ValidationError

from .auth import cipher
from .identity_models import AccountProfile, IdentityChallenge, IdentityRate, VerifiedContact
from .models import MFADevice


TERMS_VERSION = "stage2-v1"
TTL = timedelta(minutes=10)


class ChannelUnavailable(APIException):
    status_code = 503
    default_detail = "Канал подтверждения не настроен или временно недоступен."
    default_code = "channel_unavailable"


def channel_status(channel):
    if channel == "email":
        return bool(getattr(settings, "IDENTITY_EMAIL_ENABLED", False)
                    and getattr(settings, "ALLOW_OUTBOUND_EMAIL", False)
                    and (settings.EMAIL_USE_TLS or settings.EMAIL_USE_SSL)
                    and settings.EMAIL_HOST and settings.EMAIL_HOST_USER
                    and settings.EMAIL_BACKEND == "django.core.mail.backends.smtp.EmailBackend")
    if channel == "sms":
        return bool(getattr(settings, "IDENTITY_SMS_SENDER", ""))
    if channel == "google":
        from .google_oauth import configured
        return configured()
    return False


def send_contact_code(channel, destination, code, purpose="verification"):
    if not channel_status(channel):
        raise ChannelUnavailable()
    try:
        if channel == "email":
            delivered = send_mail(
                "ALL-менеджер: подтверждение",
                f"Код подтверждения: {code}\nЕсли вы его не запрашивали, игнорируйте письмо.",
                settings.DEFAULT_FROM_EMAIL, [destination], fail_silently=False,
            ) == 1
        else:
            delivered = import_string(settings.IDENTITY_SMS_SENDER)(destination, code, purpose) is True
    except Exception:
        # Provider errors may contain private destinations or credentials.
        raise ChannelUnavailable() from None
    if not delivered:
        raise ChannelUnavailable()


def normalize_identifier(raw):
    raw = raw.strip().lower()
    if len(raw) > 254:
        raise ValidationError({"identifier": "Слишком длинный контакт."})
    if "@" in raw:
        try:
            validate_email(raw)
        except DjangoValidationError:
            raise ValidationError({"identifier": "Укажите действительный email."}) from None
        return "email", raw
    raw = re.sub(r"[ ()-]", "", raw)
    if not re.fullmatch(r"\+[1-9][0-9]{7,14}", raw):
        raise ValidationError({"identifier": "Укажите email или телефон в международном формате."})
    return "sms", raw


def verified_email(user):
    return VerifiedContact.objects.filter(user=user, channel="email").values_list("value", flat=True).first()


def has_verified_contact(user):
    return VerifiedContact.objects.filter(user=user).exists()


def set_account_context(user):
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('app.user_id', %s, true)", [str(user.pk)])


def require_recent_mfa(request):
    at = getattr(request.auth, "mfa_verified_at", None)
    if not at or not request.auth.mfa_verified or timezone.now() - at > timedelta(minutes=10):
        raise PermissionDenied("Подтвердите действие кодом 2FA.", code="recent_mfa_required")


def tag(scope, value):
    return salted_hmac(f"core.identity.{scope}", str(value), algorithm="sha256").hexdigest()


def reserve(scope, value, limit, minutes=15):
    now = timezone.now()
    if not value:
        return
    bucket, _ = IdentityRate.objects.select_for_update().get_or_create(
        key=tag(scope, value), defaults={"expires_at": now + timedelta(minutes=minutes)}
    )
    if bucket.expires_at <= now:
        bucket.attempts = 0
        bucket.expires_at = now + timedelta(minutes=minutes)
    if bucket.attempts >= limit:
        raise Throttled(wait=(bucket.expires_at - now).total_seconds())
    bucket.attempts += 1
    bucket.save(update_fields=["attempts", "expires_at"])


def code_challenge(purpose, channel, destination, *, user=None, deliver=True, payload=None):
    if not channel_status(channel):
        raise ChannelUnavailable()
    code = f"{secrets.randbelow(1_000_000):06}"
    challenge = IdentityChallenge(
        purpose=purpose, user=user, channel=channel, destination=destination,
        expires_at=timezone.now() + TTL, payload=payload or {},
    )
    challenge.code_hash = tag(challenge.pk, code) if deliver else ""
    challenge.save()
    if deliver:
        send_contact_code(channel, destination, code)
    return challenge


def challenge_for(challenge_id, purpose):
    return (IdentityChallenge.objects.select_for_update()
            .filter(pk=challenge_id, purpose=purpose, consumed_at=None,
                    expires_at__gt=timezone.now(), attempts__lt=5).first())


def count_attempt(challenge):
    challenge.attempts += 1
    challenge.save(update_fields=["attempts"])


def spend(challenge):
    challenge.consumed_at = timezone.now()
    challenge.payload = {}
    challenge.code_hash = ""
    challenge.destination = ""
    challenge.save(update_fields=["consumed_at", "payload", "code_hash", "destination"])


def match_code(challenge, code):
    if not challenge:
        return False
    count_attempt(challenge)
    return bool(challenge.code_hash and constant_time_compare(challenge.code_hash, tag(challenge.pk, code)))


def begin_mfa(user, session=None):
    if user.is_superuser and not MFADevice.objects.filter(user=user, confirmed=True).exists():
        raise PermissionDenied("Сначала настройте 2FA суперадминистратора через защищённую консоль.", code="mfa_recovery_required")
    device, _ = MFADevice.objects.select_for_update().get_or_create(
        user=user, defaults={"encrypted_secret": cipher().encrypt(pyotp.random_base32().encode()).decode()}
    )
    challenge = IdentityChallenge.objects.create(
        purpose="mfa", user=user, expires_at=timezone.now()+TTL,
        payload={"session": str(session.pk) if session else "", "setup": not device.confirmed},
    )
    result = {"mfaRequired": True, "challengeId": challenge.pk}
    if not device.confirmed:
        try:
            secret = cipher().decrypt(device.encrypted_secret.encode()).decode()
        except InvalidToken:
            raise PermissionDenied("Повторную настройку 2FA должен подтвердить администратор.") from None
        result.update(setupSecret=secret, setupUri=pyotp.TOTP(secret).provisioning_uri(user.email or user.username, issuer_name="ALL-менеджер"))
    return result


def confirm_totp(device, otp, allow_setup=False):
    if not device or (not device.confirmed and not allow_setup):
        return False
    now = timezone.now()
    counter = int(now.timestamp()) // 30
    try:
        valid = pyotp.TOTP(cipher().decrypt(device.encrypted_secret.encode()).decode()).verify(otp, for_time=now)
    except (InvalidToken, ValueError, TypeError):
        return False
    if not valid or counter <= device.last_counter:
        return False
    device.confirmed = True
    device.last_counter = counter
    device.save(update_fields=["confirmed", "last_counter"])
    return True


def demo_password_context(user):
    # Only explicitly designated demo installations may retain the old
    # password-only seeded showcase. It cannot grant tenant permissions.
    from .models import Membership
    if not getattr(settings, "ALLOW_DEMO_PASSWORD_LOGIN", False) or user.is_superuser or user.is_staff:
        return False
    owners = list(Membership.objects.filter(user=user, role="owner", disabled_at=None))
    return bool(owners and all(x.permissions.get("demo_password_login") is True
                               and x.permissions.get("provisioned_demo") is True for x in owners))



def admin_session_is_current(request):
    """Reject legacy Admin cookies and cookies issued before account revocation."""
    user = request.user
    if not (user.is_authenticated and user.is_active and user.is_staff and user.is_superuser
            and request.session.get("admin_mfa") is True):
        return False
    stored = request.session.get("admin_session_epoch")
    if type(stored) is not int:
        return False
    current = AccountProfile.objects.filter(user=user).values_list("admin_session_epoch", flat=True).first()
    return stored == current
