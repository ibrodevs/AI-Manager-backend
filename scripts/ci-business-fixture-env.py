"""Provision temporary synthetic authenticators for a hosted Actions runner.

Supply private E2E_ variables directly for isolated hosting; do not log values.
"""
import base64
import os
import secrets

if os.environ.get("CI") != "true" or os.environ.get("STAGE3_SYNTHETIC_ONLY") != "1":
    raise SystemExit("This helper is restricted to synthetic CI.")
with open(os.environ["GITHUB_ENV"],"a",encoding="utf-8") as env:
    extra=('S5_MODERATOR', 'S5_MOD_DENIED', 'S5_PLATFORM', 'S5_ACCESS_OWNER', 'S5_ACCESS_STAFF', 'S5_ACCESS_TARGET', 'S5_SUPPORT_STAFF', 'S5_PUBLIC', 'S5_PUBLIC_DENIED', 'S5_MOD_COMPANY', 'S5_PLANS', 'S5_ACCESS_TENANT', 'S5_ANALYTICS', 'S5_SUPPORT_CLIENT') if os.getenv("STAGE5_SYNTHETIC_ONLY")=="1" else ()
    if os.getenv('STAGE6_SYNTHETIC_ONLY')=='1':
        extra += ('S6_OWNER',)
        passwd = secrets.token_urlsafe(30)
        print('::add-mask::'+passwd)
        print('E2E_S6_OWNER_PASSWORD='+passwd,file=env)
        print('E2E_S6_OWNER_EMAIL=s6.gateway.owner@example.invalid',file=env)
    if os.getenv("STAGE7_DEMO_FIXTURE_ONLY") == "1":
        for kind in ("ADMIN", "OWNER"):
            pwd = secrets.token_urlsafe(32)
            print("::add-mask::" + pwd)
            print(f"E2E_S7_DEMO_{kind}_PASSWORD={pwd}", file=env)
            print(f"E2E_S7_DEMO_{kind}_EMAIL=s7.demo.{kind.lower()}@example.invalid", file=env)
        extra += ("S7_DEMO_ADMIN", "S7_DEMO_OWNER")
    for role in extra+("S3_KNOWLEDGE","S3_ONBOARDING","S4_PHONE","S4_SYNC","S4_CHANNELS","S4_WIDGET","S4_NOTIFICATIONS"):
        value=base64.b32encode(secrets.token_bytes(20)).decode()
        print("::add-mask::"+value)
        print(f"E2E_{role}_TOTP={value}",file=env)
