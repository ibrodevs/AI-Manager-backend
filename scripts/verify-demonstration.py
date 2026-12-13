#!/usr/bin/env python3
"""Normal HTTP acceptance for non-owner backend runtime on local synthetic PostgreSQL only."""
import argparse
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import struct
import time
from urllib import error, request
from urllib.parse import urlsplit
from uuid import NAMESPACE_DNS, uuid4, uuid5


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def verify(api):
    split = urlsplit(api)
    if (split.scheme != "http" or split.hostname not in {"127.0.0.1", "::1", "localhost"}
            or split.path != "/api/v1" or split.username or split.password or split.query or split.fragment
            or os.environ.get("STAGE7_DEMO_FIXTURE_ONLY") != "1"):
        raise SystemExit("Select an explicitly isolated local Stage 7 fixture.")
    client = request.build_opener(request.ProxyHandler({}), NoRedirect())
    base = "/demonstration/"
    checks = []
    company = str(uuid5(NAMESPACE_DNS, "s7.demo.questionnaire.company.example.invalid"))

    def call(path, data=None, *, method=None, status=200, headers=None, label=None):
        req = request.Request(api + path, data=json.dumps(data, ensure_ascii=False).encode() if data is not None else None,
                              method=method,
                              headers={"Content-Type": "application/json", "Accept": "application/json", **(headers or {})})
        try:
            with client.open(req, timeout=15) as resp:
                code, answer = resp.status, resp.read(196608)
                if path.startswith(base) and "no-store" not in resp.headers.get("cache-control", ""):
                    raise SystemExit("Expected private no-store at " + path)
        except error.HTTPError as exc:
            code, answer = exc.code, exc.read(4096)
        if code != status:
            # Do not print request/response bodies, codes, links or credentials on error.
            raise SystemExit(f"{method or ('GET' if data is None else 'POST')} {path}: HTTP {code}, expected {status}")
        checks.append(label or f"{method or ('GET' if data is None else 'POST')} {path} {code}")
        return json.loads(answer)

    def insist(condition, message):
        if not condition:
            raise SystemExit(message)
        checks.append(message)

    def login(key, *, tenant=False):
        prefix = "E2E_S7_DEMO_" + key.upper() + "_"
        challenge = call("/auth/login/", {"identifier": f"s7.demo.{key}@example.invalid",
                                          "password": os.environ[prefix + "PASSWORD"]},
                         label=f"normal {key} login returns MFA challenge")
        insist(bool(challenge.get("mfaRequired")), f"{key} uses mandatory MFA")
        if 30 - time.time() % 30 < 4:
            time.sleep(30 - time.time() % 30 + .25)
        raw = hmac.new(base64.b32decode(os.environ[prefix + "TOTP"].upper()),
                       struct.pack(">Q", int(time.time() // 30)), hashlib.sha1).digest()
        offset = raw[-1] & 15
        otp = f"{(struct.unpack('>I', raw[offset:offset+4])[0] & 0x7fffffff) % 1000000:06d}"
        ready = call("/auth/mfa/verify/", {"challengeId": challenge["challengeId"], "otp": otp},
                     label=f"normal {key} MFA completed")
        return {"Authorization": "Bearer " + ready["token"], **({"X-Company-ID": company} if tenant else {})}

    catalog = call(base + "templates/")
    insist(catalog["enabled"] and len(catalog["templates"]) == 6, "six enabled and populated role templates")
    admin = login("admin")
    owner = login("owner", tenant=True)
    original = call(base + "admin/templates/general/", headers=admin)["template"]
    edited = call(base + "admin/templates/general/", {"description": "Новое синтетическое описание.",
                 "expectedVersion": original["version"]}, method="PATCH", headers=admin)["template"]
    insist(edited["version"] == original["version"] + 1, "audited template update increments version")
    public = call(base + "sessions/", {"role": "general", "mode": "your_business",
                   "sourceUrl": "https://demo-lab.example.invalid", "sourceConfirmed": True}, status=201)
    code, token = public["session"]["accessCode"], public["token"]
    session_header = {"X-Demo-Token": token}

    def action(name, *, expected=200, intent=None, headers=None, **fields):
        return call(base + "session/actions/", {"action": name, "requestId": intent or str(uuid4()), **fields},
                    status=expected, headers=headers or session_header, label=f"action {name} {expected}")

    call(base + "session/", headers=session_header)
    call(base + "session/", status=404)
    action("switch_role", role="clinic")
    lead_key = str(uuid4())
    lead = action("create_lead", intent=lead_key)["session"]["lead"]
    replay = action("create_lead", intent=lead_key)
    insist(replay["replayed"] and replay["session"]["lead"] == lead, "retry does not create a second synthetic lead")
    booking = action("create_booking", slotId="demo-morning")["session"]["booking"]
    action("finish")
    shared = action("approve_result_link", consent=True)["resultToken"]
    published = call(base + "session/result/shared/", headers={"X-Demo-Result-Token": shared})
    insist(published["session"]["sourceUrl"] is None and published["session"]["booking"] == booking,
           "copied result is credential-scoped and redacted")
    action("revoke_result_link")
    call(base + "session/result/shared/", headers={"X-Demo-Result-Token": shared}, status=404)

    look = call(base + "admin/review/lookup/", {"code": code, "reason": "OPS-20261213"}, headers=admin)
    decision = call(base + "admin/review/", {"code": code, "reason": "OPS-20261213",
                    "expectedVersion": look["version"], "decision": "approved",
                    "fields": {"brandName": "Новое учебное имя", "businessDescription": "Учебное описание, проверенное человеком."}},
                    headers=admin)
    preview = call(base + "transfer/preview/", {"code": code}, headers=owner)
    insist(preview["targetCompanyId"] == company and preview["version"] == decision["version"]
           and preview["skippedFields"] == ["company.name"], "preview confirms owner company and excludes a populated field")
    transfer = {"code": code, "confirm": True, "expectedCompanyId": company, "expectedVersion": preview["version"],
                "expectedFields": preview["importedFields"]}
    applied = call(base + "transfer/", transfer, headers=owner)
    insist(applied["status"] == "transferred" and applied["importedFields"] == ["company.description"],
           "one empty questionnaire field transferred")
    saved = call("/business/knowledge/questionnaire/", headers=owner)
    insist(saved["fields"]["company.name"] == "Stage 7 Demonstration Lab" and
           saved["fields"]["company.description"] == preview["fields"]["company.description"],
           "normal questionnaire route confirms unchanged name and approved description")
    replay = call(base + "transfer/", transfer, headers=owner)
    insist(replay["status"] == "already_transferred", "completed transfer retry is idempotent")
    action("revoke")
    call(base + "transfer/preview/", {"code": code}, headers=owner, status=404)
    # Keep a second, independent synthetic journey for the backup/restore witness.
    # The first session remains revoked, and this one never prepares a shared link.
    witness = call(base + "sessions/", {"role": "general", "mode": "template"}, status=201,
                   label="independent template session started for restore witness")
    witness_header = {"X-Demo-Token": witness["token"]}
    witness_lead = action("create_lead", headers=witness_header)["session"]["lead"]
    witness_booking = action("create_booking", headers=witness_header, slotId="demo-afternoon")["session"]["booking"]
    action("finish", headers=witness_header)
    retained = call(base + "session/", headers=witness_header)["session"]
    insist(retained["id"] != public["session"]["id"] and retained["state"] == "finished"
           and witness_lead and retained["lead"] == witness_lead
           and witness_booking and retained["booking"] == witness_booking
           and retained["resultLinkStatus"] == "not_requested" and not retained.get("accessCode"),
           "independent finished restore witness retains lead and booking without link or consent")
    return {"acceptedChecks": len(checks), "checks": checks, "externalDelivery": False, "providers": []}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api", required=True)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    result = verify(args.api.rstrip("/"))
    if args.report:
        args.report.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(f"Stage 7 demonstration: {result['acceptedChecks']} normal HTTP/API assertions; no outbound.")
