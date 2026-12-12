from datetime import timedelta
from io import BytesIO
from unittest.mock import patch

import pyotp
from PIL import Image
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from .auth import cipher, digest, issue_session
from .identity_models import AccountProfile, IdentityChallenge, VerifiedContact
from .models import AccessSession, Company, Membership, MFADevice


URL = "/api/v1/auth/"
PASSWORD = "Synthetic-fixture-Passphrase-94"
NEW_PASSWORD = "Local-only-New-Passphrase-97"


@override_settings(ALLOW_DEMO_PASSWORD_LOGIN=False, IDENTITY_EMAIL_ENABLED=False, IDENTITY_SMS_SENDER="")
class IdentityTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()

    def tearDown(self):
        cache.clear()

    def post(self, path, payload=None, client=None):
        return (client or self.client).post(URL + path, payload or {}, format="json")

    def signup(self, identifier, channel):
        with patch("core.identity.channel_status", return_value=True), patch("core.identity.send_contact_code") as sender:
            started = self.post("register/", {"identifier": identifier, "password": PASSWORD, "acceptedTerms": True, "name": "Synthetic owner"})
        self.assertEqual(started.status_code, 202, started.data)
        self.assertEqual(set(started.data), {"challengeId"})
        self.assertEqual(sender.call_args.args[:2], (channel, identifier))
        return self.post("register/complete/", {"challengeId": started.data["challengeId"], "code": sender.call_args.args[2]})

    def bearer(self, token):
        result = APIClient()
        result.credentials(HTTP_AUTHORIZATION="Bearer " + token)
        return result

    def test_offline_default_channels_do_not_simulate_delivery(self):
        self.assertEqual(self.client.get(URL + "channels/").data, {"email":False,"sms":False,"google":False})
        result = self.post("register/", {"identifier":"fixture@example.invalid", "password":PASSWORD, "acceptedTerms":True})
        self.assertEqual((result.status_code, result.data["code"]), (503, "channel_unavailable"))
        self.assertFalse(IdentityChallenge.objects.exists())
        self.assertFalse(VerifiedContact.objects.exists())

    def test_email_and_phone_registration_unique_verified_identity_and_consent(self):
        with patch("core.identity.channel_status", return_value=True), patch("core.identity.send_contact_code") as sender:
            rejected = self.post("register/", {"identifier":"new@example.invalid", "password":PASSWORD, "acceptedTerms":False})
            self.assertEqual(rejected.status_code, 400)
            sender.assert_not_called()
        for identifier, channel in (("new@example.invalid","email"),("+996555000010","sms")):
            with self.subTest(channel=channel):
                result = self.signup(identifier, channel)
                self.assertEqual(result.status_code, 200, result.data)
                contact = VerifiedContact.objects.get(channel=channel, value=identifier)
                self.assertTrue(AccountProfile.objects.get(user=contact.user).terms_accepted_at)
                self.assertTrue(contact.user.check_password(PASSWORD))
                self.assertNotEqual(result.data["refreshToken"], AccessSession.objects.get(user=contact.user).refresh_hash)
                with patch("core.identity.channel_status", return_value=True), patch("core.identity.send_contact_code") as sender:
                    duplicate = self.post("register/", {"identifier":identifier, "password":PASSWORD, "acceptedTerms":True})
                self.assertEqual(duplicate.status_code, 202)
                sender.assert_not_called()
                login = self.post("login/", {"identifier":identifier, "password":PASSWORD})
                self.assertIn("refreshToken", login.data)

    def test_profile_settings_and_sensitive_photo_are_account_scoped(self):
        one, two = (self.signup(f"{item}@example.invalid", "email") for item in ["one","two"])
        a, b = (self.bearer(item.data["token"]) for item in (one,two))
        result = a.patch(URL + "profile/", {"name":"Changed", "language":"ky", "notifications":False}, format="json")
        self.assertEqual((result.data["name"],result.data["language"],result.data["emailVerified"]), ("Changed","ky",True))
        reloaded = a.get(URL + "profile/").data
        self.assertEqual((reloaded["name"], reloaded["language"], reloaded["notifications"]), ("Changed","ky",False))
        image = BytesIO()
        Image.new("RGB", (2,2)).save(image, format="PNG")
        uploaded = a.put(URL + "photo/", {"photo":SimpleUploadedFile("test.png",image.getvalue(),"image/png")}, format="multipart")
        self.assertEqual(uploaded.status_code, 204)
        self.assertEqual(a.get(URL + "photo/")["Cache-Control"], "private, no-store")
        self.assertEqual(b.get(URL + "photo/").status_code, 404)
        self.assertEqual(a.get(URL + "profile/").data["hasPhoto"], True)
        self.assertEqual(a.delete(URL + "photo/").status_code, 204)

    def test_mandatory_mfa_for_owner_and_superuser_without_tenant(self):
        for label, superuser in (("owner",False),("platform",True)):
            with self.subTest(label=label):
                email = f"{label}@example.invalid"
                user = get_user_model().objects.create_user(email, email=email, password=PASSWORD,
                                                            is_staff=superuser, is_superuser=superuser)
                if not superuser:
                    tenant = Company.objects.create(name="Synthetic")
                    Membership.objects.create(user=user, company=tenant, role="owner",
                                              permissions={"demo_password_login":True,"provisioned_demo":True})
                client = self.bearer(issue_session(user))
                self.assertEqual(client.get(URL + "session/").status_code, 401)
                secret = pyotp.random_base32() if superuser else None
                if superuser:
                    locked = self.post("login/", {"email":email, "password":PASSWORD})
                    self.assertEqual(locked.status_code,403,locked.data)
                    self.assertNotIn("setupSecret", locked.data)
                    MFADevice.objects.create(user=user, encrypted_secret=cipher().encrypt(secret.encode()).decode(), confirmed=True)
                now = timezone.now()
                stable_at = now.replace(second=5 if now.second < 30 else 35)
                with patch("django.utils.timezone.now", return_value=stable_at):
                    # Derive actual RFC 6238 value at the exact fixture time.
                    login = self.post("login/", {"email":email,"password":PASSWORD})
                    self.assertTrue(login.data["mfaRequired"], login.data)
                    self.assertNotIn("token", login.data)
                    if superuser:
                        self.assertNotIn("setupSecret", login.data)
                    body = {"challengeId":login.data["challengeId"], "otp":pyotp.TOTP(secret or login.data["setupSecret"]).at(stable_at)}
                    verified = self.post("mfa/verify/", body)
                    self.assertEqual(verified.status_code, 200,verified.data)
                    self.assertEqual(self.post("mfa/verify/", body).status_code, 400)
                self.assertIn("token", verified.data)

    def test_refresh_after_access_expiry_rotation_revoke_and_logout_all(self):
        signup = self.signup("refresh@example.invalid","email")
        old, original_refresh = signup.data["token"], signup.data["refreshToken"]
        AccessSession.objects.filter(token_hash=digest(old)).update(expires_at=timezone.now()-timedelta(seconds=1))
        self.assertEqual(self.bearer(old).get(URL+"session/").status_code,401)
        rotated = self.post("refresh/",{"refreshToken":original_refresh})
        self.assertEqual(rotated.status_code,200,rotated.data)
        self.assertNotEqual(rotated.data["refreshToken"], original_refresh)
        self.assertEqual(self.post("refresh/",{"refreshToken":original_refresh}).status_code,401)
        second = self.post("login/",{"email":"refresh@example.invalid","password":PASSWORD})
        a = self.bearer(rotated.data["token"])
        listing = a.get(URL+"sessions/")
        self.assertEqual(len(listing.data),2,listing.data)
        other_id = next(session["id"] for session in listing.data if not session["current"])
        self.assertEqual(a.delete(URL+f"sessions/{other_id}/").status_code,204)
        self.assertEqual(self.post("refresh/",{"refreshToken":second.data["refreshToken"]}).status_code,401)
        self.assertEqual(a.delete(URL+"sessions/").status_code,204)
        self.assertEqual(self.post("refresh/",{"refreshToken":rotated.data["refreshToken"]}).status_code,401)

    def test_login_code_reset_password_and_contact_commit_use_real_backend_state(self):
        old_email = "before@example.invalid"
        signup = self.signup(old_email,"email")
        client = self.bearer(signup.data["token"])
        with patch("core.identity.channel_status", return_value=True), patch("core.identity.send_contact_code") as sender:
            contact = self.post("contact/start/",{"identifier":"after@example.invalid","currentPassword":PASSWORD},client)
        new_contact = self.post("contact/complete/", {"challengeId":contact.data["challengeId"], "code":sender.call_args.args[2]},client)
        self.assertEqual(new_contact.data["email"],"after@example.invalid",new_contact.data)
        self.assertEqual(self.post("login/", {"email":old_email,"password":PASSWORD}).status_code,401)
        for title in ("login-code", "password-reset"):
            with patch("core.identity.channel_status", return_value=True), patch("core.identity.send_contact_code") as sender:
                started = self.post(title+"/start/",{"identifier":"after@example.invalid"})
            body = {"challengeId":started.data["challengeId"],"code":sender.call_args.args[2]}
            if title == "password-reset":
                body["password"]=NEW_PASSWORD
            completed = self.post(title+"/complete/",body)
            self.assertEqual(completed.status_code,200 if title=="login-code" else 204,completed.data)
        self.assertEqual(client.get(URL+"sessions/").status_code,401)
        self.assertEqual(self.post("login/", {"email":"after@example.invalid","password":NEW_PASSWORD}).status_code,200)

    def test_wrong_password_rate_counter_limits_sensitive_route(self):
        for _ in range(12):
            result = self.post("login/",{"email":"synthetic@example.invalid","password":"fixture-not-authorized"})
            self.assertEqual(result.status_code,401)
        result = self.post("login/",{"email":"synthetic@example.invalid","password":"fixture-not-authorized"})
        self.assertEqual(result.status_code,429)


    def test_direct_password_change_checks_password_and_revokes_all_api_families(self):
        signup = self.signup("change@example.invalid","email")
        client = self.bearer(signup.data["token"])
        rejected = self.post("password/", {"currentPassword":"Incorrect", "password":NEW_PASSWORD}, client)
        self.assertEqual(rejected.status_code,403,rejected.data)
        changed = self.post("password/", {"currentPassword":PASSWORD, "password":NEW_PASSWORD}, client)
        self.assertEqual(changed.status_code,204,changed.data)
        self.assertEqual(client.get(URL+"session/").status_code,401)
        self.assertEqual(self.post("refresh/", {"refreshToken":signup.data["refreshToken"]}).status_code,401)
        self.assertEqual(self.post("login/", {"email":"change@example.invalid", "password":PASSWORD}).status_code,401)
        self.assertEqual(self.post("login/", {"email":"change@example.invalid", "password":NEW_PASSWORD}).status_code,200)

    def test_voluntary_enrollment_requires_password_and_rotates_to_verified_family(self):
        signup = self.signup("voluntary@example.invalid", "email")
        client = self.bearer(signup.data["token"])
        self.assertEqual(self.post("mfa/enroll/", {}, client).status_code,403)
        now = timezone.now()
        with patch("django.utils.timezone.now", return_value=now):
            challenge = self.post("mfa/enroll/", {"currentPassword":PASSWORD}, client)
            self.assertTrue(challenge.data["mfaRequired"],challenge.data)
            self.assertNotIn("token",challenge.data)
            confirmed = self.post("mfa/verify/", {
                "challengeId":challenge.data["challengeId"],
                "otp":pyotp.TOTP(challenge.data["setupSecret"]).at(now),
            })
            self.assertEqual(confirmed.status_code,200,confirmed.data)
        self.assertEqual(client.get(URL+"session/").status_code,401)
        self.assertEqual(self.post("refresh/", {"refreshToken":signup.data["refreshToken"]}).status_code,401)
        new = self.bearer(confirmed.data["token"])
        self.assertTrue(new.get(URL+"profile/").data["mfaEnabled"])

    def test_logout_everywhere_invalidates_admin_cookie_and_other_account_stays_signed_in(self):
        from django.test import Client

        now = timezone.now()
        browsers, account_users = [], []
        for index in range(2):
            email = f"admin-{index}@example.invalid"
            user = get_user_model().objects.create_superuser(email, email=email, password=PASSWORD)
            secret = pyotp.random_base32()
            MFADevice.objects.create(user=user, encrypted_secret=cipher().encrypt(secret.encode()).decode(), confirmed=True)
            browser = Client()
            with patch("django.utils.timezone.now", return_value=now):
                result = browser.post("/admin/login/?next=/admin/", {
                    "username": user.username, "password": PASSWORD, "otp": pyotp.TOTP(secret).at(now),
                })
            self.assertEqual(result.status_code,302)
            self.assertEqual(browser.get("/admin/").status_code,200)
            browsers.append(browser)
            account_users.append((user, secret))

        legacy = Client()
        legacy.force_login(account_users[0][0])
        session = legacy.session
        session["admin_mfa"] = True
        session.save()
        self.assertEqual(legacy.get("/admin/").status_code,302)

        # The same user signs into the application using the next TOTP window.
        user, secret = account_users[0]
        with patch("django.utils.timezone.now", return_value=now + timedelta(seconds=30)) as clock:
            login = self.post("login/", {"email": user.email, "password":PASSWORD})
            verified = self.post("mfa/verify/", {
                "challengeId":login.data["challengeId"], "otp":pyotp.TOTP(secret).at(clock.return_value),
            })
            self.assertEqual(verified.status_code,200,verified.data)
            app = self.bearer(verified.data["token"])
            self.assertEqual(app.delete(URL + "sessions/").status_code,204)
        self.assertEqual(browsers[0].get("/admin/").status_code,302)
        self.assertEqual(browsers[1].get("/admin/").status_code,200)
        self.assertEqual(self.post("refresh/", {"refreshToken":verified.data["refreshToken"]}).status_code,401)
