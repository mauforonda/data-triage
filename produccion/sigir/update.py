"""Update SIGIR catalog (raw) and public (curated/auto) datasets with unified Data Package v2 metadata."""

import csv
import io
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from spec import PUBLIC_RESOURCES, ResourceSpec


URL_BASE = "https://sigir-api.produccion.gob.bo"
CATALOG_URL = f"{URL_BASE}/api/public/catalog/"
HOMEPAGE_URL = "https://sigir.produccion.gob.bo/open-data"
DATAPACKAGE_SCHEMA = "https://datapackage.org/profiles/2.0/datapackage.json"
DATA_DIR = Path(__file__).parent / "data"
CATALOG_DIR = DATA_DIR / "catalog"
PUBLIC_DIR = DATA_DIR / "public"
REQUEST_TIMEOUT = (10, 60)
MAX_RETRIES = 4
PAGE_LIMIT = 100


def create_session() -> requests.Session:
    """Create an HTTP session with retries for transient failures."""
    retry = Retry(
        total=MAX_RETRIES,
        connect=MAX_RETRIES,
        read=MAX_RETRIES,
        status=MAX_RETRIES,
        backoff_factor=1,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
        respect_retry_after_header=True,
    )
    session = requests.Session()
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def get_json_data(
    session: requests.Session,
    url: str,
    params: dict[str, Any] | None = None,
) -> Any:
    """Fetch a SIGIR JSON endpoint and return its 'data' payload."""
    response = session.get(url, params=params, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    payload = response.json()
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


# ---------------------------------------------------------------------------
# Catalog collection (faithful capture + official /schema/)
# ---------------------------------------------------------------------------


def csv_download_url(dataset: dict[str, Any]) -> str:
    """Return the absolute CSV download URL for a catalog dataset."""
    for dist in dataset.get("distributions", []):
        if dist.get("format") == "csv" and dist.get("downloadUrl"):
            return urljoin(URL_BASE, dist["downloadUrl"])
    return f"{URL_BASE}/api/public/datasets/{dataset['id']}/download/?output=csv"


def download_csv(session: requests.Session, url: str, dest: Path) -> int:
    """Download a CSV as clean UTF-8 (no BOM, LF newlines) and return row count."""
    response = session.get(url, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()
    text = response.content.decode("utf-8-sig").replace("\r\n", "\n")
    dest.write_text(text, encoding="utf-8")
    row_count = sum(1 for _ in csv.reader(io.StringIO(text)))
    return max(row_count - 1, 0)


def collect_catalog(
    session: requests.Session,
    catalog: dict[str, Any],
) -> list[dict[str, Any]]:
    """Download all official catalog CSVs and return their Data Package v2 resources."""
    CATALOG_DIR.mkdir(parents=True, exist_ok=True)
    resources: list[dict[str, Any]] = []

    for dataset in catalog.get("datasets", []):
        dataset_id = dataset["id"]
        download_url = csv_download_url(dataset)
        csv_path = CATALOG_DIR / f"{dataset_id}.csv"
        rows = download_csv(session, download_url, csv_path)

        schema_url = urljoin(
            URL_BASE,
            dataset.get("schemaUrl") or f"/api/public/datasets/{dataset_id}/schema/",
        )
        schema_data = get_json_data(session, schema_url)
        fields = [
            {
                "name": col["name"],
                "type": col["type"],
                "description": col["description"],
            }
            for col in schema_data.get("columns", [])
        ]

        keywords = ["catalog"]
        if dataset.get("theme"):
            keywords.append(dataset["theme"])

        resources.append(
            {
                "name": dataset_id,
                "type": "table",
                "path": f"catalog/{dataset_id}.csv",
                "format": "csv",
                "mediatype": "text/csv",
                "encoding": "utf-8",
                "title": dataset.get("title") or schema_data.get("title") or dataset_id,
                "description": dataset.get("description") or "",
                "keywords": keywords,
                "sources": [
                    {
                        "title": dataset.get("title") or dataset_id,
                        "path": download_url,
                    }
                ],
                "schema": {
                    "fields": fields,
                    "missingValues": [""],
                },
            }
        )
        print(f"catalog/{csv_path.name} : {rows} registros")

    return resources


# ---------------------------------------------------------------------------
# Public collection (declarative curated + auto-discovery)
# ---------------------------------------------------------------------------


def fetch_public_rows(
    session: requests.Session,
    spec: ResourceSpec,
) -> list[dict[str, Any]]:
    """Fetch raw row dicts from a public endpoint according to spec.extractor."""
    url = urljoin(URL_BASE, spec.endpoint)

    if spec.extractor == "paginated":
        rows: list[dict[str, Any]] = []
        page = 1
        while True:
            data = get_json_data(session, url, params={"limit": PAGE_LIMIT, "page": page})
            items = data.get(spec.items_key, []) if isinstance(data, dict) else data
            if not items:
                break
            rows.extend(items)
            pagination = data.get("pagination", {}) if isinstance(data, dict) else {}
            if not pagination.get("hasNextPage"):
                break
            page += 1
        return rows

    if spec.extractor == "map_points":
        initial = get_json_data(session, url)
        years = initial.get("availableYears") or []
        if len(years) <= 1:
            return initial.get("points", [])
        rows = []
        for year in years:
            data = get_json_data(session, url, params={"year": year})
            rows.extend(data.get("points", []))
        return rows

    if spec.extractor == "procedures":
        data = get_json_data(session, url)
        rows = []
        for row in data.get("rows", []):
            base = {k: v for k, v in row.items() if k != "items"}
            for proc_code, details in (row.get("items") or {}).items():
                detail_fields = details if isinstance(details, dict) else {"value": details}
                rows.append({**base, "procedure": proc_code, **detail_fields})
        return rows

    if spec.extractor == "transparency_attention":
        data = get_json_data(session, url)
        rows = []
        for section in data.get("sections", []):
            summary = (section.get("attention") or {}).get("summary") or {}
            rows.append({"flow": section.get("flow"), **summary})
        return rows

    if spec.extractor == "single":
        data = get_json_data(session, url)
        return [data] if isinstance(data, dict) and data else []

    # Default: "items"
    data = get_json_data(session, url)
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return data.get(spec.items_key, [])
    return []


def resolve_path(row: dict[str, Any], path: str) -> Any:
    """Resolve a dot-separated key path in a nested dict."""
    current: Any = row
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def format_cell(value: Any) -> Any:
    """Serialize a Python value for CSV output."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return value


def flatten_one_level(row: dict[str, Any]) -> dict[str, Any]:
    """Flatten nested dicts by one level (dot-notation) for auto-discovery mode."""
    flat: dict[str, Any] = {}
    for key, val in row.items():
        if isinstance(val, dict):
            for sub_key, sub_val in val.items():
                flat[f"{key}.{sub_key}"] = sub_val
        else:
            flat[key] = val
    return flat


def detect_schema_drift(
    spec: ResourceSpec,
    raw_rows: list[dict[str, Any]],
) -> list[str]:
    """Return sorted source keys present in raw_rows that are neither selected nor ignored."""
    known: set[str] = set(spec.ignore)
    for field in spec.fields:
        sources = (field.source,) if isinstance(field.source, str) else field.source
        known.update(sources)

    observed: set[str] = set()
    for row in raw_rows:
        for key, val in row.items():
            if key in known:
                continue
            if isinstance(val, dict):
                for sub_key in val:
                    observed.add(f"{key}.{sub_key}")
            else:
                observed.add(key)

    return sorted(observed - known)


def infer_field_type(values: list[Any]) -> str:
    """Infer a Table Schema v2 primitive type from observed non-null Python values."""
    non_null = [v for v in values if v is not None and v != ""]
    if not non_null:
        return "string"
    if all(isinstance(v, bool) for v in non_null):
        return "boolean"
    if all(isinstance(v, int) and not isinstance(v, bool) for v in non_null):
        return "integer"
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in non_null):
        return "number"
    return "string"


def write_csv_rows(
    dest: Path,
    fieldnames: list[str],
    rows: list[dict[str, Any]],
) -> None:
    """Write rows to a UTF-8 CSV with LF line endings."""
    with dest.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: format_cell(row.get(k)) for k in fieldnames})


def emit_error(title: str, message: str, file_path: str = "produccion/sigir/spec.py") -> None:
    """Emit a GitHub Actions error annotation when in CI, or a plain log line locally."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::error file={file_path},title={title}::{message}")
    else:
        print(f"  [ERROR] {title}: {message}")


def collect_public(
    session: requests.Session,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Collect declared public/ datasets and return resources plus any drift/error messages."""
    PUBLIC_DIR.mkdir(parents=True, exist_ok=True)
    resources: list[dict[str, Any]] = []
    issues: list[str] = []

    for spec in PUBLIC_RESOURCES:
        try:
            raw_rows = fetch_public_rows(session, spec)
        except Exception as exc:
            msg = f"public/{spec.name}: error al consultar {spec.endpoint} ({exc})"
            issues.append(msg)
            emit_error("SIGIR fetch error", msg, file_path="produccion/sigir/update.py")
            continue

        if spec.mode == "auto":
            if not raw_rows:
                print(f"public/{spec.name}.csv : 0 registros (omitido)")
                continue
            flat_rows = [flatten_one_level(r) for r in raw_rows]
            fieldnames = list(dict.fromkeys(k for r in flat_rows for k in r.keys()))
            schema_fields = [
                {
                    "name": col,
                    "type": infer_field_type([r.get(col) for r in flat_rows]),
                }
                for col in fieldnames
            ]
            out_rows = flat_rows
        else:
            unseen = detect_schema_drift(spec, raw_rows)
            if unseen:
                msg = f"public/{spec.name}: campos nuevos no declarados: {', '.join(unseen)}"
                issues.append(msg)
                emit_error("SIGIR schema drift", msg)

            fieldnames = [f.name for f in spec.fields]
            out_rows = []
            for raw in raw_rows:
                out_row: dict[str, Any] = {}
                for f in spec.fields:
                    sources = (f.source,) if isinstance(f.source, str) else f.source
                    val = None
                    for src in sources:
                        val = resolve_path(raw, src)
                        if val is not None and val != "":
                            break
                    out_row[f.name] = val
                out_rows.append(out_row)

            schema_fields = [
                {
                    "name": f.name,
                    "type": f.type,
                    "description": f.description,
                }
                for f in spec.fields
            ]

        csv_path = PUBLIC_DIR / f"{spec.name}.csv"
        write_csv_rows(csv_path, fieldnames, out_rows)

        resources.append(
            {
                "name": spec.name,
                "type": "table",
                "path": f"public/{spec.name}.csv",
                "format": "csv",
                "mediatype": "text/csv",
                "encoding": "utf-8",
                "title": spec.title,
                "description": spec.description,
                "keywords": ["public", spec.theme],
                "sources": [
                    {
                        "title": spec.title,
                        "path": urljoin(URL_BASE, spec.endpoint),
                    }
                ],
                "schema": {
                    "fields": schema_fields,
                    "missingValues": [""],
                },
            }
        )
        print(f"public/{csv_path.name} : {len(out_rows)} registros")

    return resources, issues


# ---------------------------------------------------------------------------
# Unified Data Package v2
# ---------------------------------------------------------------------------


def build_datapackage(
    catalog: dict[str, Any],
    resources: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build a unified Frictionless Data Package v2 descriptor for all SIGIR tables."""
    publisher = catalog.get("publisher") or "SIGIR"
    datapackage: dict[str, Any] = {
        "$schema": DATAPACKAGE_SCHEMA,
        "name": "sigir",
        "title": publisher,
        "homepage": HOMEPAGE_URL,
        "sources": [
            {
                "title": publisher,
                "path": CATALOG_URL,
            }
        ],
        "resources": resources,
    }

    license_info = catalog.get("license")
    if isinstance(license_info, dict) and license_info.get("uri"):
        datapackage["licenses"] = [
            {
                "name": "CC-BY-4.0" if "by/4.0" in license_info["uri"] else "other",
                "title": license_info.get("label") or license_info["uri"],
                "path": license_info["uri"],
            }
        ]

    return datapackage


def write_github_output(key: str, value: str) -> None:
    """Write a key=value output for GitHub Actions if GITHUB_OUTPUT is configured."""
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with Path(output_path).open("a", encoding="utf-8") as handle:
            handle.write(f"{key}={value}\n")


def main() -> None:
    session = create_session()
    catalog = get_json_data(session, CATALOG_URL)

    catalog_resources = collect_catalog(session, catalog)
    public_resources, issues = collect_public(session)
    all_resources = catalog_resources + public_resources

    datapackage = build_datapackage(catalog, all_resources)
    datapackage_path = DATA_DIR / "datapackage.json"
    datapackage_path.write_text(
        json.dumps(datapackage, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"datapackage.json : {len(all_resources)} resources ({len(catalog_resources)} catalog, {len(public_resources)} public)")
    write_github_output("drift", "true" if issues else "false")


if __name__ == "__main__":
    main()
