"""Compare non-sensitive counts and synthetic invariants in two disposable PostgreSQL databases."""
import os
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
        counts={table:c.execute("select count(*) from "+table).fetchone()[0] for table in tables}
        counts["forced_rls"]=c.execute("SELECT count(*) FROM pg_class WHERE relnamespace='public'::regnamespace AND relrowsecurity AND relforcerowsecurity").fetchone()[0]
        counts["departments"]=c.execute("SELECT count(*) FROM auth_group WHERE name LIKE 'allmanager.platform.%'").fetchone()[0]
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
    if first!=restored or first["core_verifiedcontact"]<1 or first["forced_rls"]<36 or first["departments"]!=5:
        raise SystemExit("Synthetic restore invariants failed.")


if __name__=="__main__": main()
