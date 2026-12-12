"""Versioned account API. No contact is trusted before proof of control."""
from datetime import timedelta
import secrets
import uuid

from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.hashers import make_password
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone
from drf_spectacular.utils import OpenApiTypes, extend_schema
from rest_framework import serializers
from rest_framework.authentication import get_authorization_header
from rest_framework.exceptions import AuthenticationFailed, NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from . import identity as i
from .auth import digest, requires_mfa
from .identity_models import AccountProfile, IdentityChallenge, VerifiedContact
from .images import normalize_image, protected_image_response
from .models import AccessSession, Audit, Company, MFADevice, Membership
from .middleware import set_tenant


User = get_user_model()


def fresh_session(user, *, mfa_at=None, deadline=None, created_at=None, family_id=None):
    now = timezone.now()
    deadline = deadline or now + timedelta(days=7)
    token, refresh = secrets.token_urlsafe(48), secrets.token_urlsafe(48)
    AccessSession.objects.create(
        user=user, token_hash=digest(token), refresh_hash=digest(refresh),
        expires_at=min(now + timedelta(hours=12), deadline), refresh_expires_at=deadline,
        mfa_verified=mfa_at is not None, mfa_verified_at=mfa_at,
        family_started_at=created_at or now, family_id=family_id or uuid.uuid4(),
    )
    return {"token": token, "refreshToken": refresh,
            "expiresIn": max(0, int((min(now + timedelta(hours=12), deadline)-now).total_seconds())),
            "refreshExpiresIn": max(0, int((deadline-now).total_seconds()))}


def revoke(session):
    session.revoked_at = timezone.now()
    session.save(update_fields=["revoked_at"])


def revoke_family(user, session):
    candidates = AccessSession.objects.filter(user=user, revoked_at=None)
    candidates = candidates.filter(family_id=session.family_id) if session.family_id else candidates.filter(pk=session.pk)
    return candidates.update(revoked_at=timezone.now())


def revoke_all(user):
    # The caller holds the user's row lock. Epoch also invalidates Django
    # admin browser cookie sessions not represented by AccessSession.
    profile, _ = AccountProfile.objects.get_or_create(user=user)
    AccountProfile.objects.filter(pk=profile.pk).update(admin_session_epoch=F("admin_session_epoch") + 1)
    now = timezone.now()
    AccessSession.objects.filter(user=user, revoked_at=None).update(revoked_at=now)
    IdentityChallenge.objects.filter(user=user, consumed_at=None).update(
        consumed_at=now, payload={}, code_hash="", destination="",
    )


def lookup(channel, dest):
    return (VerifiedContact.objects.filter(channel=channel, value=dest, user__is_active=True)
            .select_related("user").first())


def lock_account(user):
    return User.objects.select_for_update().get(pk=user.pk)


def active_account(request):
    user = lock_account(request.user)
    if not user.is_active or not AccessSession.objects.filter(pk=request.auth.pk, user=user, revoked_at=None,
                                                              expires_at__gt=timezone.now()).exists():
        raise AuthenticationFailed()
    return user


def response(result, status=200):
    return Response(result, status=status, headers={"Cache-Control": "no-store"})


def wrong(code="invalid_challenge", status=400):
    return response({"detail":"Код или запрос недействителен.", "code":code}, status)


def validated(cls, request):
    form = cls(data=request.data)
    form.is_valid(raise_exception=True)
    return form.validated_data


def password_policy(value, user=None):
    try:
        validate_password(value, user)
    except DjangoValidationError as exc:
        raise ValidationError({"password": exc.messages}) from None


def audit_login(user):
    i.set_account_context(user)
    for member in Membership.objects.filter(user=user, disabled_at=None).order_by("created_at"):
        set_tenant(member.company_id)
        if Company.objects.filter(pk=member.company_id, archived_at__isnull=True).exclude(status__in=("closed", "suspended")).exists():
            Audit.objects.create(company_id=member.company_id, actor_name=str(user.pk),
                                 action="auth.login", entity="session")
            break


def login_result(user):
    if requires_mfa(user) or (MFADevice.objects.filter(user=user, confirmed=True).exists() and not i.demo_password_context(user)):
        return i.begin_mfa(user)
    audit_login(user)
    return fresh_session(user)


class Identifier(serializers.Serializer):
    identifier = serializers.CharField(max_length=254)


class LoginInput(serializers.Serializer):
    identifier = serializers.CharField(required=False, max_length=254)
    email = serializers.EmailField(required=False)
    phone = serializers.CharField(required=False, max_length=32)
    password = serializers.CharField(max_length=256, write_only=True, trim_whitespace=False)


class RegisterInput(Identifier):
    password = serializers.CharField(max_length=256, write_only=True, trim_whitespace=False)
    acceptedTerms = serializers.BooleanField()
    name = serializers.CharField(max_length=120, required=False, allow_blank=True)


class ChallengeInput(serializers.Serializer):
    challengeId = serializers.UUIDField()
    code = serializers.RegexField(r"^[0-9]{6}$", write_only=True)


class ResetInput(ChallengeInput):
    password = serializers.CharField(max_length=256, write_only=True, trim_whitespace=False)
    otp = serializers.RegexField(r"^[0-9]{6}$", required=False, write_only=True)


class CurrentSecret(serializers.Serializer):
    currentPassword = serializers.CharField(max_length=256, write_only=True, trim_whitespace=False)


class NewPassword(CurrentSecret):
    password = serializers.CharField(max_length=256, write_only=True, trim_whitespace=False)


class ContactInput(CurrentSecret, Identifier):
    pass


class OptionalSecret(CurrentSecret):
    currentPassword = serializers.CharField(max_length=256, required=False, write_only=True, trim_whitespace=False)


class MFAInput(serializers.Serializer):
    challengeId = serializers.UUIDField()
    otp = serializers.RegexField(r"^[0-9]{6}$", write_only=True)


class RefreshInput(serializers.Serializer):
    refreshToken = serializers.CharField(max_length=128, required=False, write_only=True)


class TokenResponse(serializers.Serializer):
    token = serializers.CharField(required=False)
    refreshToken = serializers.CharField(required=False)
    expiresIn = serializers.IntegerField(required=False)
    refreshExpiresIn = serializers.IntegerField(required=False)
    mfaRequired = serializers.BooleanField(required=False)
    challengeId = serializers.UUIDField(required=False)
    setupSecret = serializers.CharField(required=False)
    setupUri = serializers.CharField(required=False)


class ChallengeResponse(serializers.Serializer):
    challengeId = serializers.UUIDField()


class Public(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []


@extend_schema(responses=OpenApiTypes.OBJECT)
class ChannelsView(Public):
    def get(self, request):
        return response({channel: i.channel_status(channel) for channel in ("email", "sms", "google")})


@extend_schema(request=LoginInput, responses={200: TokenResponse})
class LoginView(Public):
    @transaction.atomic
    def post(self, request):
        data = validated(LoginInput, request)
        channel, dest = i.normalize_identifier(data.get("identifier") or data.get("email") or data.get("phone") or "")
        i.reserve("login-ip", request.META.get("REMOTE_ADDR"), 40)
        i.reserve("login-account", dest, 12)
        contact = lookup(channel, dest)
        # Legacy email accounts may continue using their existing password.
        # They are not treated as verified or eligible for password recovery.
        candidate = contact.user if contact else (
            User.objects.filter(email__iexact=dest, username__iexact=dest, is_active=True).first()
            if channel == "email" else None
        )
        user = authenticate(request, username=candidate.username if candidate else "unknown-" + i.tag("unknown", dest), password=data["password"])
        if not candidate or not user or user.pk != candidate.pk:
            return response({"detail": "Неверный контакт или пароль.", "code": "invalid_credentials"}, 401)
        user = lock_account(user)
        if not user.is_active or not user.check_password(data["password"]):
            return response({"detail": "Неверный контакт или пароль.", "code": "invalid_credentials"}, 401)
        i.set_account_context(user)
        return response(login_result(user))


class ContactStartView(Public):
    purpose = ""
    input_class = Identifier

    @transaction.atomic
    def post(self, request):
        data = validated(self.input_class, request)
        channel, dest = i.normalize_identifier(data["identifier"])
        i.reserve("delivery-ip", request.META.get("REMOTE_ADDR"), 25)
        i.reserve("delivery-dest", dest, 5)
        contact = lookup(channel, dest)
        user, payload = contact.user if contact else None, {}
        if self.purpose == "register":
            if not data.get("acceptedTerms"):
                raise ValidationError({"acceptedTerms": "Необходимо принять соглашение."})
            password_policy(data["password"], User(email=dest if channel == "email" else ""))
            payload = {"password": make_password(data["password"]), "name": data.get("name", "")}
            deliver = not contact and (channel != "email" or not User.objects.filter(email__iexact=dest).exists())
        else:
            deliver = user is not None
        # No HTTP difference for unknown/already registered accounts. Delivery
        # status reflects configured infrastructure only, never packet arrival.
        challenge = i.code_challenge(self.purpose, channel, dest, user=user, deliver=deliver, payload=payload if deliver else {})
        return response({"challengeId": challenge.pk}, 202)


@extend_schema(request=RegisterInput, responses={202: ChallengeResponse})
class RegisterView(ContactStartView):
    purpose = "register"
    input_class = RegisterInput


@extend_schema(request=Identifier, responses={202: ChallengeResponse})
class CodeLoginStartView(ContactStartView):
    purpose = "login_code"


@extend_schema(request=Identifier, responses={202: ChallengeResponse})
class ResetStartView(ContactStartView):
    purpose = "reset"


def complete_code(request, purpose, form=ChallengeInput):
    data = validated(form, request)
    i.reserve("verify-ip", request.META.get("REMOTE_ADDR"), 40)
    # Lock account before challenge to match password/reset/revoke ordering.
    uid = IdentityChallenge.objects.filter(pk=data["challengeId"]).values_list("user_id", flat=True).first()
    user = User.objects.select_for_update().filter(pk=uid, is_active=True).first() if uid else None
    challenge = i.challenge_for(data["challengeId"], purpose)
    if not i.match_code(challenge, data["code"]):
        return data, None, None
    if user and purpose in {"login_code", "reset"}:
        if not VerifiedContact.objects.filter(user=user, channel=challenge.channel, value=challenge.destination).exists():
            return data, None, None
    return data, challenge, user


@extend_schema(request=ChallengeInput, responses={200: TokenResponse})
class RegisterCompleteView(Public):
    @transaction.atomic
    def post(self, request):
        _, challenge, _ = complete_code(request, "register")
        if not challenge or not challenge.payload.get("password"):
            return wrong()
        email = challenge.destination if challenge.channel == "email" else ""
        try:
            with transaction.atomic():
                if email and User.objects.filter(email__iexact=email).exists():
                    return wrong()
                user = User.objects.create(
                    username=email if email and len(email) <= 150 else "acct-" + secrets.token_hex(20),
                    email=email, password=challenge.payload["password"],
                )
                VerifiedContact.objects.create(user=user, channel=challenge.channel, value=challenge.destination)
                AccountProfile.objects.create(user=user, display_name=challenge.payload["name"],
                                              terms_version=i.TERMS_VERSION, terms_accepted_at=timezone.now())
        except IntegrityError:
            return wrong()
        i.spend(challenge)
        return response(fresh_session(user))


@extend_schema(request=ChallengeInput, responses={200: TokenResponse})
class CodeLoginCompleteView(Public):
    @transaction.atomic
    def post(self, request):
        _, challenge, user = complete_code(request, "login_code")
        if not challenge or not user:
            return wrong()
        i.spend(challenge)
        i.set_account_context(user)
        # An existing unconfirmed device is not provisioning authority for
        # privileged users: they must prove the account password first.
        if requires_mfa(user) and not MFADevice.objects.filter(user=user, confirmed=True).exists():
            return response({"detail":"Сначала настройте 2FA при входе c паролем.", "code":"mfa_enrol_password_required"}, 403)
        return response(login_result(user))


@extend_schema(request=ResetInput, responses={204: None})
class ResetCompleteView(Public):
    @transaction.atomic
    def post(self, request):
        data, challenge, user = complete_code(request, "reset", ResetInput)
        if not challenge or not user:
            return wrong()
        i.set_account_context(user)
        password_policy(data["password"], user)
        device = MFADevice.objects.select_for_update().filter(user=user, confirmed=True).first()
        if requires_mfa(user) and not device:
            return response({"detail":"Для защищённого аккаунта требуется восстановление через поддержку.", "code":"mfa_recovery_required"}, 403)
        if device and not data.get("otp"):
            # Do not consume a correct contact code merely for omitting OTP.
            challenge.attempts -= 1
            challenge.save(update_fields=["attempts"])
            return response({"detail":"Введите код приложения-аутентификатора.", "code":"mfa_required"}, 403)
        if device:
            i.reserve("mfa-account", user.pk, 12)
            if not i.confirm_totp(device, data["otp"]):
                return wrong()

        user.set_password(data["password"])
        user.save(update_fields=["password"])
        revoke_all(user)
        return response(None, 204)


@extend_schema(request=MFAInput, responses={200: TokenResponse})
class MFAVerifyView(Public):
    @transaction.atomic
    def post(self, request):
        data = validated(MFAInput, request)
        i.reserve("mfa-ip", request.META.get("REMOTE_ADDR"), 40)
        uid = IdentityChallenge.objects.filter(pk=data["challengeId"]).values_list("user_id", flat=True).first()
        user = User.objects.select_for_update().filter(pk=uid, is_active=True).first() if uid else None
        challenge = i.challenge_for(data["challengeId"], "mfa")
        if not challenge or not user:
            return wrong()
        i.reserve("mfa-account", uid, 12)
        i.count_attempt(challenge)
        existing, bound = None, challenge.payload.get("session")
        if bound:
            existing = AccessSession.objects.select_for_update().filter(
                pk=bound, user=user, revoked_at=None, expires_at__gt=timezone.now()
            ).first()
            if not existing:
                return wrong()
        device = MFADevice.objects.select_for_update().filter(user=user).first()
        enrolled = bool(device and device.confirmed)
        if not i.confirm_totp(device, data["otp"], allow_setup=bool(challenge.payload.get("setup"))):
            return wrong()
        i.spend(challenge)
        if not enrolled:
            revoke_all(user)
        elif existing:
            revoke(existing)
        if not existing:
            audit_login(user)
        return response(fresh_session(
            user, mfa_at=timezone.now(),
            deadline=existing.refresh_expires_at if existing else None,
            created_at=existing.family_started_at if existing else None,
            family_id=existing.family_id if existing and enrolled else None,
        ))


@extend_schema(request=OptionalSecret, responses={200: TokenResponse})
class MFAEnrollView(APIView):
    @transaction.atomic
    def post(self, request):
        data = validated(OptionalSecret, request)
        user = active_account(request)
        i.reserve("mfa-enroll", user.pk, 8)
        if not MFADevice.objects.filter(user=user, confirmed=True).exists():
            if not user.check_password(data.get("currentPassword", "")):
                return response({"detail":"Подтвердите действующий пароль.", "code":"invalid_credentials"}, 403)
        return response(i.begin_mfa(user, request.auth))


@extend_schema(request=RefreshInput, responses={200: TokenResponse})
class RefreshView(Public):
    @transaction.atomic
    def post(self, request):
        data = validated(RefreshInput, request)
        i.reserve("refresh-ip", request.META.get("REMOTE_ADDR"), 80)
        parts = get_authorization_header(request).split()
        if data.get("refreshToken"):
            selectors = {"refresh_hash": digest(data["refreshToken"]), "refresh_expires_at__gt": timezone.now()}
        elif len(parts) == 2 and parts[0].lower() == b"bearer":
            try:
                selectors = {"token_hash": digest(parts[1].decode()), "expires_at__gt": timezone.now()}
            except UnicodeError:
                return wrong("invalid_session", 401)
        else:
            return wrong("invalid_session", 401)
        permitted = AccessSession.objects.filter(**selectors, revoked_at=None, user__is_active=True)
        uid = permitted.values_list("user_id", flat=True).first()
        user = User.objects.select_for_update().filter(pk=uid, is_active=True).first() if uid else None
        old = permitted.select_for_update().filter(user=user).first() if user else None
        if not old:
            return wrong("invalid_session", 401)
        i.set_account_context(user)
        if (requires_mfa(user) or (MFADevice.objects.filter(user=user, confirmed=True).exists()
                                   and not i.demo_password_context(user))) and not old.mfa_verified:
            return wrong("mfa_required", 401)
        revoke(old)
        return response(fresh_session(user, mfa_at=old.mfa_verified_at,
                                      deadline=old.refresh_expires_at or old.expires_at,
                                      created_at=old.family_started_at or old.created_at, family_id=old.family_id))


class ProfileFields(serializers.Serializer):
    name = serializers.CharField(required=False, max_length=120, allow_blank=True)
    language = serializers.ChoiceField(["ru", "ky", "en"], required=False)
    notifications = serializers.BooleanField(required=False)


class ProfileResponse(ProfileFields):
    email = serializers.EmailField(allow_null=True)
    phone = serializers.CharField(allow_null=True)
    emailVerified = serializers.BooleanField()
    phoneVerified = serializers.BooleanField()
    mfaRequired = serializers.BooleanField()
    hasPhoto = serializers.BooleanField()
    mfaEnabled = serializers.BooleanField()
    termsVersion = serializers.CharField(allow_blank=True)


def profile_result(user, profile=None):
    contacts = dict(VerifiedContact.objects.filter(user=user).values_list("channel", "value"))
    return response(dict(name=profile.display_name if profile else user.get_full_name(),
                         language=profile.language if profile else "ru",
                         notifications=profile.notifications if profile else True,
                         email=contacts.get("email") or user.email or None, phone=contacts.get("sms"),
                         emailVerified=bool(contacts.get("email")), phoneVerified=bool(contacts.get("sms")),
                         mfaRequired=requires_mfa(user),
                         hasPhoto=bool(profile and profile.photo),
                         termsVersion=profile.terms_version if profile else "",
                         mfaEnabled=MFADevice.objects.filter(user=user, confirmed=True).exists()))


class ProfileView(APIView):
    @extend_schema(responses=ProfileResponse)
    def get(self, request):
        return profile_result(request.user, AccountProfile.objects.filter(user=request.user).first())

    @extend_schema(request=ProfileFields, responses=ProfileResponse)
    @transaction.atomic
    def patch(self, request):
        fields = validated(ProfileFields, request)
        user = active_account(request)
        profile, _ = AccountProfile.objects.get_or_create(user=user)
        for key, value in fields.items():
            setattr(profile, "display_name" if key == "name" else key, value)
        profile.save()
        return profile_result(user, profile)


@extend_schema(request=NewPassword, responses={204: None})
class PasswordView(APIView):
    @transaction.atomic
    def post(self, request):
        fields = validated(NewPassword, request)
        user = active_account(request)
        i.reserve("password-change", user.pk, 8)
        if not user.check_password(fields["currentPassword"]):
            return response({"detail":"Подтвердите действующий пароль.", "code":"invalid_credentials"}, 403)
        password_policy(fields["password"], user)
        user.set_password(fields["password"])
        user.save(update_fields=["password"])
        revoke_all(user)
        return response(None, 204)


@extend_schema(request=ContactInput, responses={202: ChallengeResponse})
class ProfileContactStartView(APIView):
    @transaction.atomic
    def post(self, request):
        fields = validated(ContactInput, request)
        channel, dest = i.normalize_identifier(fields["identifier"])
        user = active_account(request)
        i.reserve("contact-user", user.pk, 6)
        i.reserve("delivery-dest", dest, 5)
        if not user.check_password(fields["currentPassword"]):
            return response({"detail":"Подтвердите действующий пароль.", "code":"invalid_credentials"}, 403)
        if requires_mfa(user) or MFADevice.objects.filter(user=user, confirmed=True).exists():
            i.require_recent_mfa(request)
        available = not VerifiedContact.objects.filter(channel=channel, value=dest).exclude(user=user).exists()
        if channel == "email":
            available = available and not User.objects.filter(email__iexact=dest).exclude(pk=user.pk).exists()
        challenge = i.code_challenge("contact", channel, dest, user=user, deliver=available)
        return response({"challengeId":challenge.pk}, 202)


@extend_schema(request=ChallengeInput, responses=ProfileResponse)
class ProfileContactCompleteView(APIView):
    @transaction.atomic
    def post(self, request):
        data = validated(ChallengeInput, request)
        user = active_account(request)
        i.reserve("contact-complete", user.pk, 12)
        if requires_mfa(user) or MFADevice.objects.filter(user=user, confirmed=True).exists():
            i.require_recent_mfa(request)
        challenge = i.challenge_for(data["challengeId"], "contact")
        if not challenge or challenge.user_id != user.pk or not i.match_code(challenge, data["code"]):
            return wrong()
        try:
            with transaction.atomic():
                if challenge.channel == "email":
                    if User.objects.filter(email__iexact=challenge.destination).exclude(pk=user.pk).exists():
                        return wrong()
                    # Retire legacy email username to prevent signing in with
                    # the former contact after a verified transfer.
                    if user.username.casefold() == user.email.casefold():
                        user.username = "acct-" + secrets.token_hex(20)
                    user.email = challenge.destination
                    user.save(update_fields=["email", "username"])
                VerifiedContact.objects.update_or_create(user=user, channel=challenge.channel,
                    defaults={"value":challenge.destination, "verified_at":timezone.now()})
        except IntegrityError:
            return wrong()
        i.spend(challenge)
        IdentityChallenge.objects.filter(user=user, consumed_at=None, purpose__in=["login_code", "reset", "contact"]).update(
            consumed_at=timezone.now(), destination="", payload={}, code_hash="",
        )
        return profile_result(user, AccountProfile.objects.filter(user=user).first())


class PhotoInput(serializers.Serializer):
    photo = serializers.FileField()


class PhotoView(APIView):
    parser_classes = [MultiPartParser, FormParser]

    @extend_schema(responses={(200,"image/png"): OpenApiTypes.BINARY})
    def get(self, request):
        photo = AccountProfile.objects.filter(user=request.user).values_list("photo", flat=True).first()
        if not photo:
            raise NotFound()
        return protected_image_response(photo)

    @extend_schema(request=PhotoInput, responses={204:None})
    @transaction.atomic
    def put(self, request):
        uploaded = validated(PhotoInput, request)["photo"]
        photo = normalize_image(uploaded)
        user = active_account(request)
        AccountProfile.objects.update_or_create(user=user, defaults={"photo":photo})
        return response(None, 204)

    @extend_schema(responses={204:None})
    def delete(self, request):
        AccountProfile.objects.filter(user=request.user).update(photo=b"")
        return response(None, 204)


class RevokeSessionView(APIView):
    @extend_schema(operation_id="auth_revoke_session", responses={204:None})
    @transaction.atomic
    def delete(self, request, session_id):
        user = lock_account(request.user)
        target = AccessSession.objects.filter(pk=session_id, user=user).first()
        if not target:
            raise NotFound()
        revoke_family(user, target)
        return response(None, 204)
