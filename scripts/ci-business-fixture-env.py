"""Provision temporary synthetic authenticators for a hosted Actions runner.

Supply private E2E_ variables directly for isolated hosting; do not log values.
"""
import base64
import os
import secrets

if os.environ.get("CI") != "true" or os.environ.get("STAGE3_SYNTHETIC_ONLY") != "1":
    raise SystemExit("This helper is restricted to synthetic CI.")
with open(os.environ["GITHUB_ENV"],"a",encoding="utf-8") as env:
    for role in ("S3_KNOWLEDGE","S3_ONBOARDING","S4_PHONE","S4_SYNC","S4_CHANNELS","S4_WIDGET","S4_NOTIFICATIONS"):
        value=base64.b32encode(secrets.token_bytes(20)).decode()
        print("::add-mask::"+value)
        print(f"E2E_{role}_TOTP={value}",file=env)
