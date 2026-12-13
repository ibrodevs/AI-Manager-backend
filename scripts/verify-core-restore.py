"""Compare non-sensitive counts and synthetic invariants in two disposable PostgreSQL databases."""
import os, hashlib
from urllib.parse import urlsplit
import psycopg


def fingerprint(url):
    with psycopg.connect(url) as c:
        tables=["auth_user","core_company","core_membership","core_branch","core_verifiedcontact","core_accountprofile","core_accesssession","core_audit","django_migrations"]
        if os.environ.get("STAGE3_SYNTHETIC_ONLY")=="1":
            tables.extend(["core_knowledgeentry","core_crmleadworkflow","core_businessonboarding",
                           "core_clinicticket","core_clinicwait","core_calendarexception","core_appointment"])
        if os.environ.get("STAGE4_SYNTHETIC_ONLY")=="1":
            tables.extend(["core_channelbinding","core_deliveryjob","core_deliverytransition","core_inboxthread",
                "core_inboxmessage","core_phoneleg","core_phonecallback","core_phonemedia","core_widgetinstallation",
                "core_widgetlocator","core_widgetvisitor","core_syncconnection","core_syncmapping","core_syncattempt"])
        if os.environ.get("STAGE5_SYNTHETIC_ONLY")=="1":
            tables.extend(["core_moderationqueue","core_moderationreviewevent","core_planversion","core_companyplanaccess",
                           "core_planaccessrevision","core_platformoperationaudit","core_publicrequest","core_supportindex",
                           "core_supportticket","core_supportreply","core_supporthistory","core_supportfile"])
        if os.environ.get("STAGE6_SYNTHETIC_ONLY")=="1":
            tables.extend(["core_gatewaytenantpolicy","core_gatewayconsent","core_gatewaysession",
                           "core_gatewaycall","core_gatewayaudit","core_gatewayevent"])
        if os.environ.get("STAGE7_DEMO_FIXTURE_ONLY") == "1":
            tables.extend(["core_demotemplate", "core_demosession", "core_demoquota", "core_demotransfer"])
        counts={table:c.execute("select count(*) from "+table).fetchone()[0] for table in tables}
        counts["forced_rls"]=c.execute("SELECT count(*) FROM pg_class WHERE relnamespace='public'::regnamespace AND relrowsecurity AND relforcerowsecurity").fetchone()[0]
        counts["departments"]=c.execute("SELECT count(*) FROM auth_group WHERE name LIKE 'allmanager.platform.%'").fetchone()[0]
        if os.environ.get("STAGE5_SYNTHETIC_ONLY")=="1":
            witness=["core_moderationqueue","core_moderationreviewevent","core_planversion","core_companyplanaccess",
                     "core_planaccessrevision","core_platformoperationaudit","core_publicrequest","core_supportindex",
                     "core_supportticket","core_supportreply","core_supporthistory","core_supportfile"]
            digest=hashlib.sha256()
            for table in witness:
                key="company_id" if table=="core_moderationqueue" else "ticket_key" if table=="core_supportindex" else "id"
                digest.update((table+"\n").encode())
                for value, in c.execute("SELECT row_to_json(t)::text FROM "+table+" AS t ORDER BY "+key):
                    digest.update(value.encode()+b"\n")
            counts["platform_synthetic_row_sha256"]=digest.hexdigest()
        if os.environ.get("STAGE6_SYNTHETIC_ONLY")=="1":
            digest=hashlib.sha256()
            for table in ("core_gatewaytenantpolicy","core_gatewayconsent","core_gatewaysession",
                          "core_gatewaycall","core_gatewayaudit","core_gatewayevent","core_appointment",
                          "core_lead","core_conversation","core_message","core_questionnaire"):
                digest.update((table+"\n").encode())
                for (value,) in c.execute("SELECT row_to_json(t)::text FROM "+table+" AS t ORDER BY id"):
                    digest.update(value.encode()+b"\n")
            counts["gateway_synthetic_row_sha256"]=digest.hexdigest()
        if os.environ.get("STAGE7_DEMO_FIXTURE_ONLY") == "1":
            # Only the digest leaves this process. Include all four new tables and stable keys, not merely their sizes.
            digest = hashlib.sha256()
            for table, key in (("core_demotemplate", "slug"), ("core_demosession", "id"),
                               ("core_demoquota", "window"), ("core_demotransfer", "id")):
                digest.update((table + "\n").encode())
                for (value,) in c.execute('SELECT row_to_json(t)::text FROM '+table+' AS t ORDER BY "'+key+'"'):
                    digest.update(value.encode() + b"\n")
            counts["demo_synthetic_row_sha256"] = digest.hexdigest()
            counts["demo_witness"] = c.execute("SELECT count(*) FROM core_demosession WHERE state='finished' AND lead IS NOT NULL AND booking IS NOT NULL").fetchone()[0]
        return counts


def main():
    if os.environ.get("STAGE2_SYNTHETIC_ONLY")!="1":
        raise SystemExit("Run only on dedicated synthetic databases.")
    src,dst=os.environ["DATABASE_URL"],os.environ["RESTORE_DATABASE_URL"]
    a,b=urlsplit(src),urlsplit(dst)
    if (a.hostname,a.port)!=(b.hostname,b.port) or a.path==b.path:
        raise SystemExit("Expected two distinct databases on the same isolated host.")
    first,restored=fingerprint(src),fingerprint(dst)
    print("Source / restore counts (no records or credentials):",first,restored)
    if os.environ.get("STAGE3_SYNTHETIC_ONLY")=="1" and (first["forced_rls"]<55 or first["core_knowledgeentry"]<1):
        raise SystemExit("Stage 3 workflow restore invariants failed.")
    if os.getenv("STAGE4_SYNTHETIC_ONLY")=="1" and (first["forced_rls"]<75 or first["core_widgetinstallation"]<1 or first["core_phonecallback"]<1 or first["core_inboxthread"]<1):
        raise SystemExit("Stage 4 communications restore invariants failed.")
    if os.environ.get("STAGE5_SYNTHETIC_ONLY")=="1" and (first["forced_rls"]<83 or first["core_planversion"]<1 or any(first[t]<1 for t in ("core_publicrequest","core_supportfile","core_moderationreviewevent","core_planaccessrevision","core_platformoperationaudit"))):
        raise SystemExit("Stage 5 platform restore invariants failed.")
    if os.environ.get("STAGE6_SYNTHETIC_ONLY")=="1" and (first["forced_rls"]<89 or
        any(first[t]<1 for t in ("core_gatewayconsent","core_gatewaytenantpolicy","core_gatewayevent","core_gatewaycall","core_gatewayaudit","core_gatewaysession"))):
        raise SystemExit("Stage 6 consent/run/ledger/audit restore invariants failed.")
    if os.environ.get("STAGE7_DEMO_FIXTURE_ONLY") == "1":
        if first["core_demotemplate"] != 6 or first["forced_rls"] < 91:
            raise SystemExit("Stage 7 restore: six templates and tenant + anonymous FORCE RLS required.")
        if os.environ.get("STAGE7_REQUIRE_DEMO_WITNESS") == "1" and first["demo_witness"] < 1:
            raise SystemExit("Stage 7 restore: populated synthetic demo receipt required.")
    if first!=restored or first["core_verifiedcontact"]<1 or first["forced_rls"]<36 or first["departments"]!=5:
        raise SystemExit("Synthetic restore invariants failed.")


if __name__=="__main__": main()
