"""Authorization code + PKCE; fixed Google endpoints; disabled without an explicit client."""
import base64
import hashlib
import http.client
import json
import secrets
from datetime import timedelta
from functools import lru_cache
from urllib.parse import urlencode, urlsplit

import jwt
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed, ValidationError
from . import identity as i
from .auth import cipher, digest
from .google_identity import GoogleIdentity
from .identity_models import IdentityChallenge, AccountProfile, VerifiedContact
from .identity_views import Public, validated, response, login_result, TokenResponse

START_URL = "https://accounts.google.com/o/oauth2/v2/auth"
CERTS_URL = "https://www.googleapis.com/oauth2/v3/certs"
TTL = timedelta(minutes=5)


def configured():
    url = urlsplit(getattr(settings, "GOOGLE_REDIRECT_URI", ""))
    return bool(getattr(settings, "GOOGLE_CLIENT_ID", "") and getattr(settings, "GOOGLE_CLIENT_SECRET", "")
                and url.scheme=="https" and url.netloc and not url.username and not url.password
                and not url.query and not url.fragment and url.path=="/api/identity/google/callback")


def challenge(code):
    return base64.urlsafe_b64encode(hashlib.sha256(code.encode("ascii")).digest()).decode().rstrip("=")


@lru_cache(maxsize=1)
def google_keys():
    return jwt.PyJWKClient(CERTS_URL, timeout=4)


def exchange_and_verify(code, verifier):
    conn=http.client.HTTPSConnection("oauth2.googleapis.com",timeout=5)
    try:
        form=urlencode(dict(code=code, client_id=settings.GOOGLE_CLIENT_ID,
            client_secret=settings.GOOGLE_CLIENT_SECRET, redirect_uri=settings.GOOGLE_REDIRECT_URI,
            grant_type="authorization_code", code_verifier=verifier))
        conn.request("POST","/token",form,{"Content-Type":"application/x-www-form-urlencoded"})
        reply=conn.getresponse()
        raw=reply.read(32769)
        if reply.status!=200 or len(raw)>32768: raise ValueError()
        token=json.loads(raw)["id_token"]
        key=google_keys().get_signing_key_from_jwt(token)
        return jwt.decode(token,key.key,algorithms=["RS256"],audience=settings.GOOGLE_CLIENT_ID,
            issuer=["https://accounts.google.com","accounts.google.com"],
            options={"require":["iss","sub","aud","iat","exp","nonce"]},leeway=30)
    except Exception:
        # No OAuth code, tokens, responses, personal data or upstream traces in the response.
        raise AuthenticationFailed("Не удалось проверить вход через Google.", code="google_verification_failed") from None
    finally:
        conn.close()


class StartInput(serializers.Serializer):
    acceptedTerms=serializers.BooleanField(default=False)
class StartOutput(serializers.Serializer):
    authorizationUrl=serializers.URLField()
    browserToken=serializers.CharField()
class CompleteInput(serializers.Serializer):
    state=serializers.CharField(max_length=160)
    code=serializers.CharField(max_length=4096)
    browserToken=serializers.CharField(max_length=128)


class GoogleStart(Public):
    @extend_schema(request=StartInput,responses=StartOutput,tags=["Identity"])
    def post(self,request):
        data=validated(StartInput,request)
        if not configured(): raise i.ChannelUnavailable()
        with transaction.atomic():
            browser,nonce,verifier=secrets.token_urlsafe(40),secrets.token_urlsafe(40),secrets.token_urlsafe(48)
            item=IdentityChallenge.objects.create(purpose="google_oidc",code_hash=digest(browser),expires_at=timezone.now()+TTL,
                payload={"nonce":digest(nonce),"verifier":cipher().encrypt(verifier.encode()).decode(),"terms":data["acceptedTerms"]})
        query=urlencode(dict(client_id=settings.GOOGLE_CLIENT_ID,redirect_uri=settings.GOOGLE_REDIRECT_URI,
            response_type="code",scope="openid email profile",state=str(item.pk),nonce=nonce,code_challenge=challenge(verifier),code_challenge_method="S256"))
        return response({"authorizationUrl":START_URL+"?"+query,"browserToken":browser})


class GoogleComplete(Public):
    @extend_schema(request=CompleteInput,responses=TokenResponse,tags=["Identity"])
    def post(self,request):
        if not configured(): raise i.ChannelUnavailable()
        data=validated(CompleteInput,request)
        try:
            from uuid import UUID
            state=UUID(data["state"])
        except ValueError:
            raise AuthenticationFailed("Запрос Google недействителен.") from None
        with transaction.atomic():
            item=IdentityChallenge.objects.select_for_update().filter(pk=state,purpose="google_oidc",consumed_at=None,expires_at__gt=timezone.now()).first()
            if not item or not constant_time_compare(digest(data["browserToken"]),item.code_hash):
                raise AuthenticationFailed("Запрос Google недействителен.")
            payload=item.payload
            item.payload={}; item.code_hash=""; item.consumed_at=timezone.now(); item.save(update_fields=["payload","code_hash","consumed_at"])
        claims=exchange_and_verify(data["code"],cipher().decrypt(payload["verifier"].encode()).decode())
        sub=claims.get("sub"); nonce=claims.get("nonce","")
        if not (isinstance(sub,str) and 0<len(sub)<=255 and isinstance(nonce,str)
                and constant_time_compare(digest(nonce),payload["nonce"])
                and claims.get("azp",settings.GOOGLE_CLIENT_ID)==settings.GOOGLE_CLIENT_ID):
            raise AuthenticationFailed("Не удалось проверить вход через Google.")
        with transaction.atomic():
            record=GoogleIdentity.objects.select_for_update().select_related("user").filter(subject=sub).first()
            if record:
                user=record.user
                if not user.is_active: raise AuthenticationFailed("Учётная запись недоступна.")
            else:
                if not payload["terms"]:
                    return response({"detail":"Примите соглашения на странице регистрации.","code":"google_terms_required"},400)
                email=claims.get("email","")
                if not isinstance(email,str) or claims.get("email_verified") is not True:
                    raise ValidationError("Требуется подтверждённый Google адрес.")
                channel,email=i.normalize_identifier(email)
                if channel!="email" or not (email.endswith("@gmail.com") or
                        (isinstance(claims.get("hd"),str) and claims["hd"].lower()==email.rsplit("@",1)[-1])):
                    raise ValidationError("Для этого адреса подтвердите контакт обычной регистрацией.")
                User=get_user_model()
                if User.objects.filter(email__iexact=email).exists() or VerifiedContact.objects.filter(channel="email",value=email).exists():
                    # Never link by a mutable email claim alone.
                    return response({"detail":"Воспользуйтесь существующим способом входа.","code":"existing_signin_required"},409)
                try:
                    with transaction.atomic():
                        user=User.objects.create_user(username="google:"+secrets.token_hex(16),email=email,password=None)
                        GoogleIdentity.objects.create(subject=sub,user=user)
                        VerifiedContact.objects.create(user=user,channel="email",value=email)
                        AccountProfile.objects.create(user=user,display_name=str(claims.get("name",""))[:120],
                            terms_version=i.TERMS_VERSION,terms_accepted_at=timezone.now())
                except IntegrityError:
                    return response({"detail":"Повторите вход.","code":"account_conflict"},409)
            i.set_account_context(user)
            return response(login_result(user))
