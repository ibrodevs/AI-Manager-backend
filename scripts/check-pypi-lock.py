"""Check public PyPI advisories for this repository's committed exact pins.

No application records, environment variables, source code or credentials are read
or submitted. A network/data error is a failed check, not a clean result.
"""
import concurrent.futures
import json
import time
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen
from packaging.requirements import Requirement
from packaging.version import Version

def inspect_pin(requirement):
    specs=list(requirement.specifier)
    if requirement.url or len(specs)!=1 or specs[0].operator!="==": raise ValueError("Expected an exact public package pin.")
    name,version=requirement.name,specs[0].version
    endpoint="https://pypi.org/pypi/"+quote(name,safe="")+"/"+quote(version,safe="")+"/json"
    for attempt in range(3):
        try:
            with urlopen(Request(endpoint,headers={"Accept":"application/json","User-Agent":"allmanager-public-pins/1"}), timeout=12) as response:
                info=json.load(response)
            if Version(info["info"]["version"])!=Version(version) or not isinstance(info["vulnerabilities"],list):
                raise ValueError("Unexpected registry response.")
            return name,[a["id"] for a in info["vulnerabilities"] if not a.get("withdrawn")]
        except (OSError,KeyError,ValueError):
            if attempt==2: raise RuntimeError(f"Could not verify advisory data for {name}.") from None
            time.sleep(attempt+1)

if __name__=="__main__":
    lock=Path(__file__).resolve().parents[1]/"requirements.txt"
    pins=[Requirement(line.strip()) for line in lock.read_text().splitlines() if line.strip() and not line.lstrip().startswith("#")]
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool: checked=list(pool.map(inspect_pin,pins))
    issues={name:ids for name,ids in checked if ids}
    print(f"PyPI release records checked: {len(checked)}; packages with active public advisories: {len(issues)}.")
    for package,ids in issues.items(): print(package,", ".join(ids))
    if issues: raise SystemExit(1)
