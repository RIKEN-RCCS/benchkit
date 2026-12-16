import csv
import os
from datetime import date
from urllib.parse import urlsplit

# Default path for system_info.csv under the repository config/ directory.
# Can be overridden with the SYSTEM_INFO_CSV environment variable.
_DEFAULT_CSV = os.path.join(
    os.path.dirname(__file__), "..", "..", "config", "system_info.csv"
)
SYSTEM_INFO_CSV = os.environ.get("SYSTEM_INFO_CSV", _DEFAULT_CSV)


def _lifecycle_fields(row):
    status = (row.get("lifecycle_status") or "").strip() or "active"
    if status not in {"active", "retirement_planned", "retired"}:
        status = "unknown"

    retirement_date = (row.get("retirement_date") or "").strip()
    if status in {"retirement_planned", "retired"} and retirement_date:
        try:
            if date.fromisoformat(retirement_date).isoformat() != retirement_date:
                retirement_date = ""
        except ValueError:
            retirement_date = ""
    else:
        retirement_date = ""

    official_url = (row.get("official_url") or "").strip()
    try:
        parsed = urlsplit(official_url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or any(c.isspace() or ord(c) < 32 for c in official_url)
                or "\\" in official_url):
            official_url = ""
    except ValueError:
        official_url = ""

    return {"lifecycle_status": status, "retirement_date": retirement_date,
            "official_url": official_url}


def _load_csv():
    """Load system metadata from the configured CSV file."""
    info = {}
    order = []
    path = os.path.normpath(SYSTEM_INFO_CSV)

    if not os.path.exists(path):
        return info, order

    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        rows = []
        for row in reader:
            system = row["system"].strip()
            rows.append((system, row))

        # Sort by display_order when possible; unknown values fall to the end.
        def sort_key(item):
            try:
                return int(item[1].get("display_order", "999"))
            except (ValueError, TypeError):
                return 999

        rows.sort(key=sort_key)

        for system, row in rows:
            order.append(system)
            info[system] = {
                "name": (row.get("name") or "").strip() or system,
                "cpu_name": row.get("cpu_name", "-").strip(),
                "cpu_per_node": row.get("cpu_per_node", "-").strip(),
                "cpu_cores": row.get("cpu_cores", "-").strip(),
                "gpu_name": row.get("gpu_name", "-").strip(),
                "gpu_per_node": row.get("gpu_per_node", "-").strip(),
                "memory": row.get("memory", "-").strip(),
                "node_interconnect": (row.get("node_interconnect") or "").strip(),
                **_lifecycle_fields(row),
            }

    return info, order


# Load the CSV once at module import time.
_SYSTEM_INFO, _SYSTEM_ORDER = _load_csv()


def get_system_info(system_name):
    """Return metadata for a single system name."""
    return _SYSTEM_INFO.get(
        system_name,
        {
            "name": system_name,
            "cpu_name": "Unknown System",
            "cpu_per_node": "-",
            "cpu_cores": "-",
            "gpu_name": "-",
            "gpu_per_node": "-",
            "memory": "-",
            "node_interconnect": "",
            "lifecycle_status": "unknown",
            "retirement_date": "",
            "official_url": "",
        },
    )


def get_all_systems_info():
    """Return all system metadata while preserving display order."""
    ordered = {}
    for name in _SYSTEM_ORDER:
        ordered[name] = _SYSTEM_INFO[name]

    # Keep any extra entries even if they were not present in the order list.
    for name, info in _SYSTEM_INFO.items():
        if name not in ordered:
            ordered[name] = info
    return ordered


def summarize_systems_info(systems_info):
    """Return lightweight summary counts for the system list page."""
    total_count = len(systems_info)
    gpu_enabled_count = 0

    for info in systems_info.values():
        gpu_name = (info.get("gpu_name") or "-").strip()
        if gpu_name and gpu_name != "-":
            gpu_enabled_count += 1

    return {
        "total_count": total_count,
        "gpu_enabled_count": gpu_enabled_count,
        "cpu_only_count": total_count - gpu_enabled_count,
    }


def systems_page_context():
    """Separate retired systems only on Systems, not in Result filters."""
    current, retired = {}, {}
    for system, info in get_all_systems_info().items():
        group = retired if info.get("lifecycle_status") == "retired" else current
        group[system] = info
    return {
        "systems_info": current,
        "retired_systems": retired,
        "systems_summary": summarize_systems_info(current),
    }
