from datetime import timedelta
import json
from urllib.parse import urlsplit,parse_qs
from unittest.mock import MagicMock, patch
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from django.contrib.auth import get_user_model
from django.test import TestCase,override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from .google_identity import GoogleIdentity
from .google_oauth import exchange_and_verify
from .identity_models import VerifiedContact


@override_settings(GOOGLE_CLIENT_ID="unit-client",GOOGLE_CLIENT_SECRET="not-a-service-key",
                   GOOGLE_REDIRECT_URI="https://frontend.example.invalid/api/identity/google/callback")
class GoogleOIDCContractTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear(); self.addCleanup(cache.clear)
        self.client=APIClient()

    def start(self,terms=True):
        r=self.client.post("/api/v1/auth/google/start/",{"acceptedTerms":terms},format="json")
        self.assertEqual(r.status_code,200); loc=urlsplit(r.data["authorizationUrl"])
        self.assertEqual(loc.netloc,"accounts.google.com")
        args=parse_qs(loc.query); self.assertEqual(args["code_challenge_method"],["S256"])
        claims={"sub":"reserved-test-subject","nonce":args["nonce"][0],"azp":"unit-client",
                "email":"google-fixture@example.invalid","email_verified":True,"hd":"example.invalid"}
        return {"state":args["state"][0],"browserToken":r.data["browserToken"],"code":"synthetic-code"},claims

    def finish(self,body,claims):
        with patch("core.google_oauth.exchange_and_verify",return_value=claims):
            return self.client.post("/api/v1/auth/google/complete/",body,format="json")

    def test_terms_verified_contact_and_single_use_bound_callback(self):
        body,claims=self.start(False)
        self.assertEqual(self.finish(body,claims).data["code"],"google_terms_required")
        body,claims=self.start()
        r=self.finish(body,claims);self.assertEqual(r.status_code,200);self.assertIn("token",r.data)
        self.assertTrue(VerifiedContact.objects.filter(value=claims["email"]).exists())
        self.assertEqual(GoogleIdentity.objects.count(),1)
        self.assertIn(self.finish(body,claims).status_code,(401,403))
        # Identity is always the stable subject on the subsequent ordinary login.
        body,claims=self.start(False); self.assertIn("token",self.finish(body,claims).data)
        self.assertEqual(GoogleIdentity.objects.count(),1)

    def test_existing_address_is_not_automatically_linked_or_promoted(self):
        body,claims=self.start()
        get_user_model().objects.create_user(username=claims["email"],email=claims["email"])
        self.assertEqual(self.finish(body,claims).status_code,409)
        self.assertFalse(GoogleIdentity.objects.exists())

    @override_settings(GOOGLE_CLIENT_SECRET="")
    def test_without_credentials_no_external_request_or_fake_success(self):
        with patch("core.google_oauth.exchange_and_verify") as external:
            self.assertEqual(self.client.post("/api/v1/auth/google/start/",{}).status_code,503)
            self.assertEqual(self.client.post("/api/v1/auth/google/complete/",{}).status_code,503)
            external.assert_not_called()

    def test_signed_offline_claims_use_expected_issuer_audience_and_key(self):
        private=rsa.generate_private_key(public_exponent=65537,key_size=2048)
        now=timezone.now()
        token=jwt.encode({"sub":"synthetic","iss":"https://accounts.google.com","aud":"unit-client",
                          "iat":now,"exp":now+timedelta(minutes=5),"nonce":"local-nonce"},private,algorithm="RS256")
        server=MagicMock();server.getresponse.return_value.status=200
        server.getresponse.return_value.read.return_value=json.dumps({"id_token":token}).encode()
        keys=MagicMock();keys.get_signing_key_from_jwt.return_value.key=private.public_key()
        with patch("core.google_oauth.http.client.HTTPSConnection",return_value=server),patch("core.google_oauth.google_keys",return_value=keys):
            self.assertEqual(exchange_and_verify("one-use-fixture","pkce-fixture")["sub"],"synthetic")
