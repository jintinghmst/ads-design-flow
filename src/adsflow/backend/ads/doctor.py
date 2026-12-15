"""``adsflow-doctor``: check this machine's ADS installation for the backend.

Prints where ADS and its Python are, and the parameter names of every component the backend
places, next to the names ``components.py`` expects, so an UNVERIFIED row can be corrected.
Run it once on a new ADS machine or release; it checks out a Schematic/Layout licence.
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

from .components import COMPONENTS
from .session import ads_python, call_worker, hpeesof_dir


def check() -> dict:
    out = {"HPEESOF_DIR": str(hpeesof_dir()) if hpeesof_dir() else None,
           "ads_python": str(ads_python()) if ads_python() else None}
    if out["ads_python"] is None:
        out["verdict"] = "ADS not found: set HPEESOF_DIR to the ADS 2027 installation folder"
        return out
    with tempfile.TemporaryDirectory() as tmp:
        probe = [[lib, cell] for lib, cell, _, _ in COMPONENTS.values()]
        res = call_worker({"op": "doctor", "workspace": str(Path(tmp) / "doctor_wrk"), "library": "doctor_lib",
                           "cell": "adsflow_doctor", "probe": probe}, timeout=600)
    out |= {k: v for k, v in res.items() if k != "components"}
    rows, bad = {}, []
    for kind, (lib, cell, names, verified) in COMPONENTS.items():
        have = res["components"].get(f"{lib}:{cell}")
        missing = [n for n in names.values() if not isinstance(have, list) or n not in have]
        rows[kind] = {"component": f"{lib}:{cell}", "expects": list(names.values()), "has": have,
                      "missing": missing, "was_verified": verified}
        if missing:
            bad.append(kind)
    out["components"] = rows
    out["verdict"] = ("every component and parameter the backend uses exists" if not bad else
                      f"fix backend/ads/components.py for: {', '.join(bad)} (see 'has' for the real names)")
    return out


def main() -> None:
    res = check()
    json.dump(res, sys.stdout, indent=1)
    sys.stdout.write("\n")
    sys.exit(0 if res.get("verdict", "").startswith("every") else 1)


if __name__ == "__main__":
    main()
