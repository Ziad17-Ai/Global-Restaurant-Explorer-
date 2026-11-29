"""Generate a self-contained, dbt-inspired interactive HTML architecture DAG.

Scans the live repository (Python AST imports, SQL tables/views and schemas,
Dockerfiles, config, and CI/CD workflows) and combines that auto-synced
metadata with architectural documentation to emit
``docs/architecture-explorer.html``.

Re-run whenever files are added, edited, or moved:
    python scripts/generate_architecture_dag.py
"""

from __future__ import annotations

import ast
import json
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATE_PATH = Path(__file__).resolve().parent / "architecture_explorer_template.html"
GLOSSARY_TEMPLATE_PATH = (
    Path(__file__).resolve().parent / "architecture_glossary_template.html"
)
DEFAULT_OUTPUT_PATH = REPO_ROOT / "docs" / "architecture-explorer.html"
DEFAULT_GLOSSARY_PATH = REPO_ROOT / "docs" / "architecture-glossary.html"

PYTHON_PACKAGES: tuple[tuple[str, str], ...] = (
    ("pipeline", "pipeline"),
    ("web/backend", "backend"),
    ("web/streamlit", "streamlit"),
)

DOCKERFILE_MAP: dict[str, Path] = {
    "pipeline": REPO_ROOT / "pipeline" / "Dockerfile",
    "backend": REPO_ROOT / "web" / "backend" / "Dockerfile",
    "streamlit": REPO_ROOT / "web" / "streamlit" / "Dockerfile",
}

MIN_LAYER_PARTS = 2
MIN_WEB_LAYER_PARTS = 3


@dataclass
class ModuleInfo:
    """Auto-discovered metadata for a single Python module."""

    module: str
    path: str
    image: str
    layer: str
    summary: str
    loc: int
    classes: list[str] = field(default_factory=list)
    functions: list[str] = field(default_factory=list)
    internal_imports: list[str] = field(default_factory=list)
    external_imports: list[str] = field(default_factory=list)


@dataclass
class SqlEntityInfo:
    """Auto-discovered metadata and column schema for a SQL table or view."""

    name: str
    kind: str  # "operational", "silver", "gold_table", "gold_view"
    source_file: str
    upstream: list[str] = field(default_factory=list)
    columns_count: int = 0
    schema: list[dict[str, str]] = field(default_factory=list)


def _infer_layer(rel_path: Path, image: str) -> str:
    """Infer the architectural layer from a module's relative path."""
    parts = rel_path.parts
    if image == "pipeline":
        return parts[1] if len(parts) > MIN_LAYER_PARTS else "core"
    return parts[2] if len(parts) > MIN_WEB_LAYER_PARTS else "core"


def _classify_import(
    name: str,
    known_modules: set[str],
    internal: set[str],
    external: set[str],
) -> None:
    """Classify an import name as internal repo module or external package."""
    if name in known_modules:
        internal.add(name)
        return
    parts = name.split(".")
    for idx in range(len(parts) - 1, 0, -1):
        prefix = ".".join(parts[:idx])
        if prefix in known_modules:
            internal.add(prefix)
            return
    root = parts[0]
    if root not in {"__future__", "pipeline", "web"}:
        external.add(root)


def _extract_imports(
    tree: ast.AST,
    known_modules: set[str],
) -> tuple[list[str], list[str]]:
    """Separate internal repo module imports from third-party imports."""
    internal: set[str] = set()
    external: set[str] = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _classify_import(alias.name, known_modules, internal, external)
        elif isinstance(node, ast.ImportFrom) and node.module:
            base = node.module
            matched_child = False
            for alias in node.names:
                candidate = f"{base}.{alias.name}"
                if candidate in known_modules:
                    internal.add(candidate)
                    matched_child = True
            if not matched_child:
                _classify_import(base, known_modules, internal, external)

    return sorted(internal), sorted(external)


def scan_python_modules(repo_root: Path) -> list[ModuleInfo]:
    """Scan pipeline/, web/backend/, and web/streamlit/ using Python AST."""
    file_entries: list[tuple[Path, str, str]] = []
    known_modules: set[str] = set()

    for rel_dir, image in PYTHON_PACKAGES:
        base_dir = repo_root / rel_dir
        if not base_dir.is_dir():
            continue
        for py_file in sorted(base_dir.rglob("*.py")):
            if "__pycache__" in py_file.parts or py_file.name == "__init__.py":
                continue
            rel_path = py_file.relative_to(repo_root)
            mod_name = ".".join(rel_path.with_suffix("").parts)
            known_modules.add(mod_name)
            file_entries.append((py_file, mod_name, image))

    modules: list[ModuleInfo] = []
    for py_file, mod_name, image in file_entries:
        rel_path = py_file.relative_to(repo_root)
        text = py_file.read_text(encoding="utf-8")
        loc = len(text.splitlines())
        try:
            tree = ast.parse(text)
        except SyntaxError:
            modules.append(
                ModuleInfo(
                    module=mod_name,
                    path=rel_path.as_posix(),
                    image=image,
                    layer=_infer_layer(rel_path, image),
                    summary="Python module (syntax parse skipped).",
                    loc=loc,
                )
            )
            continue

        raw_doc = ast.get_docstring(tree) or ""
        summary = raw_doc.splitlines()[0].strip() if raw_doc else "No module docstring."
        classes = [n.name for n in tree.body if isinstance(n, ast.ClassDef)]
        functions = [
            n.name
            for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and not n.name.startswith("_")
        ]
        internal, external = _extract_imports(tree, known_modules)
        internal = [imp for imp in internal if imp != mod_name]

        modules.append(
            ModuleInfo(
                module=mod_name,
                path=rel_path.as_posix(),
                image=image,
                layer=_infer_layer(rel_path, image),
                summary=summary,
                loc=loc,
                classes=classes,
                functions=functions,
                internal_imports=internal,
                external_imports=external,
            )
        )

    return modules


def _split_top_level_commas(sql_clause: str) -> list[str]:
    """Split a SQL SELECT or column list on top-level commas outside parens."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_single = False
    for ch in sql_clause:
        if ch == "'":
            in_single = not in_single
        elif not in_single:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                item = "".join(buf).strip()
                if item:
                    parts.append(item)
                buf = []
                continue
        buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_table_schema(body: str) -> list[dict[str, str]]:
    """Extract column names, SQL types, nullability, and key constraints."""
    pk_cols: set[str] = set()
    unique_cols: set[str] = set()
    spatial_cols: set[str] = set()
    fk_targets: dict[str, str] = {}

    for pk_match in re.finditer(
        r"PRIMARY\s+KEY\s*\(([^)]+)\)", body, flags=re.IGNORECASE
    ):
        for col in pk_match.group(1).split(","):
            pk_cols.add(col.strip(" `"))
    for uq_match in re.finditer(
        r"UNIQUE\s+(?:KEY|INDEX)\s+\w+\s*\(([^)]+)\)", body, flags=re.IGNORECASE
    ):
        for col in uq_match.group(1).split(","):
            unique_cols.add(col.strip(" `"))
    for sp_match in re.finditer(
        r"SPATIAL\s+(?:KEY|INDEX)\s+\w+\s*\(([^)]+)\)", body, flags=re.IGNORECASE
    ):
        for col in sp_match.group(1).split(","):
            spatial_cols.add(col.strip(" `"))
    for fk_match in re.finditer(
        r"FOREIGN\s+KEY\s*\(`?(\w+)`?\)\s*REFERENCES\s+`?(\w+)`?",
        body,
        flags=re.IGNORECASE,
    ):
        fk_targets[fk_match.group(1)] = fk_match.group(2)

    columns: list[dict[str, str]] = []
    constraint_prefix = re.compile(
        r"^(PRIMARY|UNIQUE|KEY|INDEX|SPATIAL|FULLTEXT|CONSTRAINT|FOREIGN|CHECK)\b",
        re.IGNORECASE,
    )
    for raw_line in body.splitlines():
        line = raw_line.strip().rstrip(",")
        if not line or line.startswith("--") or constraint_prefix.match(line):
            continue
        col_match = re.match(r"^`?(\w+)`?\s+(.+)$", line)
        if not col_match:
            continue
        col_name = col_match.group(1)
        rest = col_match.group(2).strip()
        type_match = re.match(
            r"^([A-Z]+(?:\s*\([^)]*\))?(?:\s+UNSIGNED)?(?:\s+SRID\s+\d+)?)",
            rest,
            flags=re.IGNORECASE,
        )
        col_type = type_match.group(1).strip() if type_match else rest.split()[0]

        tags: list[str] = []
        if col_name in pk_cols:
            tags.append("PK")
        if col_name in fk_targets:
            tags.append(f"FK -> {fk_targets[col_name]}")
        if col_name in unique_cols:
            tags.append("UNIQUE")
        if col_name in spatial_cols:
            tags.append("SPATIAL")
        if re.search(r"\bNOT\s+NULL\b", rest, flags=re.IGNORECASE):
            tags.append("NOT NULL")
        elif re.search(r"\bNULL\b", rest, flags=re.IGNORECASE):
            tags.append("NULL")
        if re.search(r"\bAUTO_INCREMENT\b", rest, flags=re.IGNORECASE):
            tags.append("AUTO_INC")

        columns.append(
            {
                "name": col_name,
                "type": col_type,
                "tags": ", ".join(tags),
            }
        )
    return columns


def _parse_view_schema(view_body: str) -> list[dict[str, str]]:
    """Extract output column names and expressions from a Gold SQL view."""
    select_match = re.search(
        r"\bSELECT\b(.*?)\bFROM\b", view_body, flags=re.IGNORECASE | re.DOTALL
    )
    if not select_match:
        return []
    columns: list[dict[str, str]] = []
    for expr_raw in _split_top_level_commas(select_match.group(1)):
        expr = " ".join(expr_raw.split())
        alias_match = re.search(r"\bAS\s+`?(\w+)`?$", expr, flags=re.IGNORECASE)
        if alias_match:
            col_name = alias_match.group(1)
            source_expr = expr[: alias_match.start()].strip()
        else:
            col_name = expr.split(".")[-1].strip(" `")
            source_expr = expr
        is_agg = bool(
            re.search(
                r"\b(COUNT|SUM|AVG|MIN|MAX|GROUP_CONCAT|ROUND|COALESCE)\s*\(",
                source_expr,
                flags=re.IGNORECASE,
            )
        )
        columns.append(
            {
                "name": col_name,
                "type": source_expr,
                "tags": "AGG" if is_agg else "VIEW COL",
            }
        )
    return columns


def scan_sql_lineage(repo_root: Path) -> list[SqlEntityInfo]:
    """Extract tables, foreign-key lineage, Gold views, and column schemas."""
    entities: list[SqlEntityInfo] = []
    operational_tables = {
        "source_metadata",
        "pipeline_runs",
        "ingestion_batches",
        "data_quality_issues",
    }

    tables_file = repo_root / "sql" / "001_create_tables.sql"
    if tables_file.is_file():
        sql_text = tables_file.read_text(encoding="utf-8")
        table_pattern = re.compile(
            r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?`?(\w+)`?\s*\((.*?)\)\s*ENGINE",
            re.IGNORECASE | re.DOTALL,
        )
        fk_pattern = re.compile(r"REFERENCES\s+`?(\w+)`?", re.IGNORECASE)
        for match in table_pattern.finditer(sql_text):
            name = match.group(1)
            body = match.group(2)
            fks = sorted({fk for fk in fk_pattern.findall(body) if fk != name})
            schema = _parse_table_schema(body)
            if name == "gold_map_points":
                kind = "gold_table"
                fks = sorted(
                    set(fks)
                    | {
                        "restaurants",
                        "locations",
                        "cities",
                        "countries",
                        "restaurant_cuisines",
                        "cuisines",
                    }
                )
            elif name in operational_tables:
                kind = "operational"
            else:
                kind = "silver"
            entities.append(
                SqlEntityInfo(
                    name=name,
                    kind=kind,
                    source_file="sql/001_create_tables.sql",
                    upstream=fks,
                    columns_count=len(schema),
                    schema=schema,
                )
            )

    views_file = repo_root / "sql" / "002_create_gold_views.sql"
    if views_file.is_file():
        sql_text = views_file.read_text(encoding="utf-8")
        view_pattern = re.compile(
            r"CREATE\s+OR\s+REPLACE\s+(?:SQL\s+SECURITY\s+INVOKER\s+)?"
            r"VIEW\s+`?(\w+)`?\s+AS\s+(.*?);",
            re.IGNORECASE | re.DOTALL,
        )
        ref_pattern = re.compile(r"\b(?:FROM|JOIN)\s+`?(\w+)`?", re.IGNORECASE)
        known_tables = {e.name for e in entities}
        for match in view_pattern.finditer(sql_text):
            name = match.group(1)
            body = match.group(2)
            refs = sorted(
                {ref for ref in ref_pattern.findall(body) if ref in known_tables}
            )
            schema = _parse_view_schema(body)
            entities.append(
                SqlEntityInfo(
                    name=name,
                    kind="gold_view",
                    source_file="sql/002_create_gold_views.sql",
                    upstream=refs,
                    columns_count=len(schema),
                    schema=schema,
                )
            )

    return entities


def scan_dockerfile(path: Path) -> dict[str, Any]:
    """Extract base image, exposed port, entrypoint/cmd, and copied assets."""
    if not path.is_file():
        return {"exists": False, "path": path.as_posix()}
    lines = path.read_text(encoding="utf-8").splitlines()
    base_image = ""
    exposed: list[str] = []
    entrypoint = ""
    copied: list[str] = []
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        upper = line.upper()
        if upper.startswith("FROM "):
            base_image = line.split()[1]
        elif upper.startswith("EXPOSE "):
            exposed.extend(line.split()[1:])
        elif upper.startswith(("ENTRYPOINT ", "CMD ")):
            entrypoint = line
        elif upper.startswith("COPY "):
            parts = line.split()
            if len(parts) >= MIN_WEB_LAYER_PARTS:
                copied.append(" ".join(parts[1:]))
    return {
        "exists": True,
        "path": path.relative_to(REPO_ROOT).as_posix(),
        "base_image": base_image,
        "exposed_ports": exposed,
        "entrypoint": entrypoint,
        "copied_assets": copied,
    }


def _files_for(
    modules: list[ModuleInfo],
    *,
    image: str | None = None,
    layers: set[str] | None = None,
    module_names: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Return compact file descriptors matching the given filter."""
    result: list[dict[str, Any]] = []
    for mod in modules:
        if image and mod.image != image:
            continue
        if layers and mod.layer not in layers:
            continue
        if module_names and mod.module not in module_names:
            continue
        result.append(
            {
                "path": mod.path,
                "module": mod.module,
                "layer": mod.layer,
                "loc": mod.loc,
                "summary": mod.summary,
                "classes": mod.classes,
                "functions": mod.functions,
            }
        )
    return result


def build_production_view(
    modules: list[ModuleInfo],
    dockerfiles: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Build View 1: Production Deployment DAG centered on the 3 Docker images."""
    nodes = [
        {
            "id": "cicd_acr",
            "label": "GitHub Actions + ACR",
            "subtitle": "OIDC (OpenID Connect) Build & Push",
            "kind": "infra",
            "group": "CI/CD (Continuous Integration / Deployment)",
            "col": 0,
            "summary": (
                "Builds all 3 linux/amd64 Docker images via passwordless Azure "
                "OIDC (OpenID Connect), pushes them to ACR (Azure Container "
                "Registry) as :<sha> and :latest, and rolls out the ACA (Azure "
                "Container Apps) services and Scheduled Job."
            ),
            "inputs": ["Git push to main", "pipeline/Dockerfile", "web/*/Dockerfile"],
            "outputs": ["3 immutable Docker images in ACR (Azure Container Registry)"],
            "rules": [
                "CI (Continuous Integration) gate (ruff, mypy, pytest) runs on "
                "every PR (Pull Request) with zero secrets.",
                "OIDC (OpenID Connect) federated credentials — no long-lived "
                "Azure client secrets.",
            ],
            "files": [
                {
                    "path": ".github/workflows/ci.yml",
                    "summary": "Lint, format, type-check, and pytest quality gates.",
                },
                {
                    "path": ".github/workflows/build-push-acr.yml",
                    "summary": (
                        "Matrix-builds the 3 Docker images and deploys to Azure."
                    ),
                },
            ],
        },
        {
            "id": "kaggle_api",
            "label": "Kaggle Dataset API",
            "subtitle": "Upstream Zomato CSV (Comma-Separated Values)",
            "kind": "external",
            "group": "External Sources",
            "col": 0,
            "summary": (
                "Programmatic API (Application Programming Interface) source for "
                "the Zomato global restaurant dataset. Checked weekly for "
                "version metadata and SHA-256 (Secure Hash Algorithm 256-bit) "
                "changes before downloading."
            ),
            "inputs": ["KAGGLE_USERNAME + KAGGLE_KEY (Azure Key Vault / .env)"],
            "outputs": ["Raw zomato.csv (Comma-Separated Values, latin-1 encoded)"],
            "rules": [
                "Never manually downloaded; skipped if SHA-256 checksum is unchanged.",
            ],
            "files": _files_for(
                modules, module_names={"pipeline.ingestion.kaggle_source"}
            ),
        },
        {
            "id": "img_pipeline",
            "label": "Image 1: ETL Pipeline",
            "subtitle": "pipeline/Dockerfile • ACA Job (@weekly)",
            "kind": "docker",
            "imageKey": "pipeline",
            "group": "3 Production Docker Images",
            "col": 1,
            "drilldown": "etl_sql",
            "drilldownLabel": "Open ETL & SQL Lineage →",
            "summary": (
                "Independent ETL (Extract, Transform, Load) batch container "
                "(job-eatosphere-etl) running weekly as an ACA (Azure Container "
                "Apps) Scheduled Job (or Apache Airflow locally). Ingests raw "
                "CSV into Bronze, enforces the 15% quarantine gate, upserts "
                "Silver MySQL tables, and rebuilds Gold views & spatial points."
            ),
            "inputs": [
                "Kaggle API CSV (Comma-Separated Values)",
                "config/settings.toml & config/cuisine_map.csv",
                "MYSQL_PIPELINE_USER — RW (Read-Write) credentials",
            ],
            "outputs": [
                "Append-only Bronze files",
                "Silver MySQL upserts & quarantine audit rows",
                "Gold views + gold_map_points (SRID 4326 — WGS 84)",
            ],
            "rules": [
                "MUST NOT import fastapi, streamlit, sqlalchemy, or web.*.",
                "Aborts Silver/Gold promotion if rejected_records / read > 15%.",
                "Runs as UID (User Identifier) 50000:0 to match local Airflow.",
            ],
            "dockerfile": dockerfiles["pipeline"],
            "files": _files_for(modules, image="pipeline"),
        },
        {
            "id": "azure_blob",
            "label": "Azure Blob (Bronze)",
            "subtitle": "Append-Only Raw Storage",
            "kind": "storage",
            "group": "Shared Data Layer",
            "col": 2,
            "summary": (
                "Immutable Bronze landing zone storing timestamped ingestion "
                "batches at <source>/<yyyy-mm-dd>/<batch_id>/<file>. Falls back "
                "to local data/bronze/ when running offline."
            ),
            "inputs": [
                "Raw CSV bytes + SHA-256 (Secure Hash Algorithm 256-bit) checksum"
            ],
            "outputs": ["Auditable raw snapshots for replay and debugging"],
            "rules": [
                "Append-only — never overwrite historical Bronze batches.",
            ],
            "files": _files_for(
                modules, module_names={"pipeline.ingestion.bronze_storage"}
            ),
        },
        {
            "id": "mysql_db",
            "label": "Azure MySQL 8.0",
            "subtitle": "Silver Tables + Gold SQL Views & Spatial",
            "kind": "database",
            "group": "Shared Data Layer",
            "col": 2,
            "drilldown": "etl_sql",
            "drilldownLabel": "Inspect SQL Table & View DAG →",
            "summary": (
                "Central SQL (Structured Query Language) relational store "
                "(InnoDB, utf8mb4) holding 4 operational tables, 6 normalized "
                "Silver tables, 1 Gold spatial table (SPATIAL INDEX on POINT "
                "SRID 4326 — WGS 84), and 5 Gold views."
            ),
            "inputs": ["RW (Read-Write) user: MYSQL_PIPELINE_USER (ETL only)"],
            "outputs": ["RO (Read-Only) user: MYSQL_APP_USER (FastAPI only)"],
            "rules": [
                "Verified TLS (Transport Layer Security) enforced when "
                "MYSQL_TLS_ENABLED=TRUE.",
                "Rebuildable numbered scripts in sql/ (no ALTER migrations).",
                "Zero direct access from Streamlit — Backend reads only.",
            ],
            "files": [
                {
                    "path": "sql/000_reset.sql",
                    "summary": (
                        "Drops Gold views, Silver tables, and operational tables "
                        "in FK (Foreign Key)-safe order."
                    ),
                },
                {
                    "path": "sql/001_create_tables.sql",
                    "summary": (
                        "Creates all 11 tables and seeds source_metadata + "
                        "15 countries."
                    ),
                },
                {
                    "path": "sql/002_create_gold_views.sql",
                    "summary": (
                        "Creates 5 SQL SECURITY INVOKER Gold analytical & search views."
                    ),
                },
            ],
        },
        {
            "id": "hf_inference",
            "label": "Hugging Face Inference",
            "subtitle": "Optional LLM (Large Language Model)",
            "kind": "external",
            "group": "External Sources",
            "col": 2,
            "summary": (
                "Optional Tier-1 NLP (Natural Language Processing) parser backed "
                "by an LLM (Large Language Model — Qwen3-32B) via Hugging Face "
                "Inference Providers (temperature=0, 5s timeout, 256 max tokens). "
                "Grounded with live DB vocabulary and falls back to local ONNX."
            ),
            "inputs": ["Grounded system prompt + user query (<=500 chars)"],
            "outputs": [
                "Constrained SearchParams JSON (JavaScript Object Notation) — never SQL"
            ],
            "rules": [
                "Never generates SQL; strict Pydantic extra='forbid' validation.",
            ],
            "files": _files_for(
                modules, module_names={"web.backend.services.nlp_adapter"}
            ),
        },
        {
            "id": "img_backend",
            "label": "Image 2: FastAPI Backend",
            "subtitle": "web/backend/Dockerfile • Port 8000",
            "kind": "docker",
            "imageKey": "backend",
            "group": "3 Production Docker Images",
            "col": 3,
            "drilldown": "nl_search",
            "drilldownLabel": "Open NL Search & API Flow →",
            "summary": (
                "Independent 3-tier REST (Representational State Transfer) API "
                "container (ca-eatosphere-backend: Routers -> Services -> "
                "Repositories). Pre-bakes the local all-MiniLM-L6-v2 ONNX "
                "(Open Neural Network Exchange) embedding model for $0 search."
            ),
            "inputs": [
                "HTTP (Hypertext Transfer Protocol) requests on :8000 (/api/*)",
                "MYSQL_APP_USER — RO (Read-Only)",
                "Pre-baked ONNX model + optional HF_API_KEY",
            ],
            "outputs": ["Typed Pydantic JSON (JavaScript Object Notation) responses"],
            "rules": [
                "SQL lives ONLY in repositories/ (no pymysql in routers/services).",
                "Plain def routes for PyMySQL; parameterized %(name)s queries only.",
                "MUST NOT import streamlit, airflow, sqlalchemy, or pipeline.*.",
            ],
            "dockerfile": dockerfiles["backend"],
            "files": _files_for(modules, image="backend"),
        },
        {
            "id": "img_streamlit",
            "label": "Image 3: Streamlit UI",
            "subtitle": "web/streamlit/Dockerfile • Port 8501",
            "kind": "docker",
            "imageKey": "streamlit",
            "group": "3 Production Docker Images",
            "col": 4,
            "drilldown": "code_ast",
            "drilldownLabel": "Open Code AST Import DAG →",
            "summary": (
                "Independent UI (User Interface) container "
                "(ca-eatosphere-streamlit) serving 7 pages in the Editorial "
                "Paper & Ink theme. Holds zero database credentials and talks "
                "only to FastAPI over HTTP via api_client.py."
            ),
            "inputs": [
                "STREAMLIT_BACKEND_URL — HTTP to FastAPI :8000",
                "Browser user interactions on :8501",
            ],
            "outputs": ["Interactive cards, maps, charts, NL search, and status UI"],
            "rules": [
                "Zero DB credentials; never imports pymysql, pipeline, or backend.",
                "Only api_client.py may import httpx/requests.",
                "Never uses st.secrets; raw HTML blocked except card_styles.py.",
            ],
            "dockerfile": dockerfiles["streamlit"],
            "files": _files_for(modules, image="streamlit"),
        },
        {
            "id": "end_user",
            "label": "End User Browser",
            "subtitle": "Desktop & Mobile (375px+)",
            "kind": "external",
            "group": "Consumers",
            "col": 5,
            "summary": (
                "Diners, analysts, and stakeholders exploring global restaurants, "
                "interactive maps, natural-language search, destination profiles, "
                "and pipeline freshness telemetry."
            ),
            "inputs": [
                "HTTPS (Hypertext Transfer Protocol Secure) to ACA Ingress (:8501)"
            ],
            "outputs": ["Structured filters, map clicks, and natural-language prompts"],
            "rules": [
                "Every map/chart is paired with an accessible table equivalent.",
            ],
            "files": [],
        },
    ]

    edges = [
        {"from": "cicd_acr", "to": "img_pipeline", "label": "build & deploy"},
        {"from": "cicd_acr", "to": "img_backend", "label": "build & deploy"},
        {"from": "cicd_acr", "to": "img_streamlit", "label": "build & deploy"},
        {"from": "kaggle_api", "to": "img_pipeline", "label": "weekly CSV fetch"},
        {"from": "img_pipeline", "to": "azure_blob", "label": "append Bronze"},
        {"from": "img_pipeline", "to": "mysql_db", "label": "PyMySQL RW"},
        {"from": "mysql_db", "to": "img_backend", "label": "PyMySQL RO"},
        {
            "from": "hf_inference",
            "to": "img_backend",
            "label": "optional JSON",
            "style": "dashed",
        },
        {"from": "img_backend", "to": "img_streamlit", "label": "HTTP /api/*"},
        {"from": "img_streamlit", "to": "end_user", "label": "Web UI :8501"},
    ]

    return {
        "id": "production",
        "title": "Production Deployment (3 Docker Images)",
        "description": (
            "Start here: how EatoSphere runs in production as 3 independent "
            "Docker images connected only through explicit storage and HTTP "
            "boundaries."
        ),
        "nodes": nodes,
        "edges": edges,
    }


def build_etl_sql_view(
    modules: list[ModuleInfo],
    sql_entities: list[SqlEntityInfo],
) -> dict[str, Any]:
    """Build View 2: dbt-style ETL Medallion & SQL Table/View Lineage DAG."""
    nodes: list[dict[str, Any]] = [
        {
            "id": "etl_extract",
            "label": "Kaggle Extract & Checksum",
            "subtitle": "pipeline/ingestion/",
            "kind": "etl",
            "group": "1. Bronze Ingestion",
            "col": 0,
            "summary": (
                "Checks Kaggle dataset version metadata and SHA-256 checksum. "
                "Skips unchanged datasets or streams new CSVs into Bronze."
            ),
            "inputs": ["Kaggle API", "config/settings.toml"],
            "outputs": ["Bronze CSV batch + SHA-256 hash"],
            "rules": ["Idempotent change detection before any DB write."],
            "files": _files_for(modules, image="pipeline", layers={"ingestion"}),
        },
        {
            "id": "etl_transform",
            "label": "Standardize & Validate",
            "subtitle": "pipeline/transform/ + quality/",
            "kind": "etl",
            "group": "2. Transform & 15% Gate",
            "col": 1,
            "summary": (
                "Repairs mojibake, maps cuisines via config/cuisine_map.csv, "
                "converts costs to Decimal USD, sets 0-ratings to NULL, validates "
                "coordinates, and enforces the 15% quarantine quality gate."
            ),
            "inputs": ["Raw Bronze CSV rows", "config/cuisine_map.csv"],
            "outputs": ["Clean Silver records + quarantined reject rows"],
            "rules": [
                "Aborts Silver/Gold promotion if rejected / read > 15%.",
                "Money uses Decimal (never float); unrated stored as NULL.",
            ],
            "files": _files_for(
                modules, image="pipeline", layers={"transform", "quality"}
            ),
        },
        {
            "id": "etl_silver_load",
            "label": "Silver Incremental Upsert",
            "subtitle": "pipeline/load/silver_loader.py",
            "kind": "etl",
            "group": "2. Transform & 15% Gate",
            "col": 2,
            "summary": (
                "Upserts normalized records into MySQL Silver tables on "
                "(source_id, source_restaurant_id), skipping unchanged "
                "record_hash rows and advancing last_seen_batch_id."
            ),
            "inputs": ["Validated Silver records + run/batch metadata"],
            "outputs": ["Normalized Silver tables + data_quality_issues"],
            "rules": ["Parameterized PyMySQL queries only; never pandas.to_sql."],
            "files": _files_for(
                modules,
                module_names={
                    "pipeline.load.db",
                    "pipeline.load.run_repository",
                    "pipeline.load.silver_loader",
                },
            ),
        },
    ]

    edges: list[dict[str, Any]] = [
        {"from": "etl_extract", "to": "etl_transform", "label": "raw CSV rows"},
        {"from": "etl_transform", "to": "etl_silver_load", "label": "passed <=15%"},
    ]

    sql_summaries: dict[str, str] = {
        "source_metadata": (
            "Catalog of data sources, attribution, and license (Zomato CC0 1.0)."
        ),
        "pipeline_runs": (
            "Tracks every ETL execution status, duration, and quality gate outcome."
        ),
        "ingestion_batches": (
            "Records each Bronze batch checksum, file path, and row counts."
        ),
        "data_quality_issues": (
            "Quarantine table storing rejected/warning rows with rule_name & JSON."
        ),
        "countries": (
            "Reference table of 15 countries with ISO code and ISO 4217 currency."
        ),
        "cities": "Normalized cities linked to countries.",
        "locations": "Normalized localities & addresses linked to cities.",
        "cuisines": "Canonical cuisine vocabulary with parent cuisine_group.",
        "restaurants": (
            "Core Silver restaurant entity with Decimal USD cost, NULL unrated "
            "ratings, and record_hash."
        ),
        "restaurant_cuisines": (
            "Many-to-many bridge linking restaurants to canonical cuisines."
        ),
        "gold_map_points": (
            "Spatial Gold table with POINT SRID 4326 + SPATIAL INDEX refreshed "
            "by gold_loader.py."
        ),
        "gold_restaurant_search": (
            "Primary denormalized Gold view powering FastAPI search and NL search."
        ),
        "gold_city_cuisine_stats": (
            "Gold aggregation view of counts & ratings per city and cuisine."
        ),
        "gold_locality_cost": (
            "Gold aggregation view of average cost for two (local & USD)."
        ),
        "gold_rating_distribution": (
            "Gold view bucketing rated vs. Unrated venues for analytics charts."
        ),
        "gold_geographic_coverage": (
            "Gold view summarizing country/city coverage and geolocated counts."
        ),
    }

    kind_to_col = {
        "operational": 3,
        "silver": 3,
        "gold_table": 4,
        "gold_view": 4,
    }
    kind_to_group = {
        "operational": "3. Operational Tables (MySQL)",
        "silver": "3. Silver Normalized Tables (MySQL)",
        "gold_table": "4. Gold Spatial & Views (MySQL)",
        "gold_view": "4. Gold Spatial & Views (MySQL)",
    }

    sql_names = {e.name for e in sql_entities}
    for ent in sql_entities:
        node_id = f"sql_{ent.name}"
        subtitle = (
            f"SQL View • {ent.columns_count} cols"
            if ent.kind == "gold_view"
            else f"{ent.columns_count} cols • {ent.source_file}"
        )
        nodes.append(
            {
                "id": node_id,
                "label": ent.name,
                "subtitle": subtitle,
                "kind": ent.kind,
                "group": kind_to_group[ent.kind],
                "col": kind_to_col[ent.kind],
                "summary": sql_summaries.get(
                    ent.name,
                    f"Auto-discovered SQL {ent.kind} from {ent.source_file}.",
                ),
                "schema": ent.schema,
                "inputs": ent.upstream or ["Seeded / loaded by Silver upsert"],
                "outputs": (
                    ["Queried read-only by FastAPI repositories"]
                    if ent.kind.startswith("gold")
                    else ["Feeds downstream Gold views & spatial table"]
                ),
                "rules": (
                    ["SQL SECURITY INVOKER view; rebuilt by gold_loader.py."]
                    if ent.kind == "gold_view"
                    else ["InnoDB, utf8mb4_0900_ai_ci."]
                ),
                "files": [{"path": ent.source_file, "summary": subtitle}],
            }
        )
        if ent.kind in {"operational", "silver"}:
            edges.append(
                {
                    "from": "etl_silver_load",
                    "to": node_id,
                    "label": "upsert" if ent.kind == "silver" else "audit log",
                }
            )
        for up in ent.upstream:
            if up in sql_names:
                edges.append(
                    {
                        "from": f"sql_{up}",
                        "to": node_id,
                        "label": "SQL JOIN" if ent.kind.startswith("gold") else "FK",
                    }
                )

    return {
        "id": "etl_sql",
        "title": "ETL & SQL Lineage",
        "description": (
            "Auto-synced ETL (Extract, Transform, Load) and SQL (Structured "
            "Query Language) lineage from Kaggle ingestion through the 15% "
            "quality gate into Silver normalized tables and Gold views & "
            "spatial index."
        ),
        "nodes": nodes,
        "edges": edges,
    }


def build_nl_search_view(modules: list[ModuleInfo]) -> dict[str, Any]:
    """Build View 3: Constrained Natural-Language Search & Parameterized SQL Flow."""
    nodes = [
        {
            "id": "nl_ui",
            "label": "NL Search Page",
            "subtitle": "web/streamlit/pages/nl_search.py",
            "kind": "ui",
            "group": "Image 3: Streamlit",
            "col": 0,
            "summary": (
                "Captures the user's English prompt (and previous_params for "
                "stateless follow-ups), calls api_client.py, and displays "
                "transparent interpreted filters alongside restaurant cards."
            ),
            "inputs": ["User prompt (1-500 chars)", "Optional previous_params"],
            "outputs": ["POST /api/search/nl via api_client.py"],
            "rules": ["Zero DB access; untrusted text escaped before display."],
            "files": _files_for(
                modules,
                module_names={
                    "web.streamlit.pages.nl_search",
                    "web.streamlit.api_client",
                },
            ),
        },
        {
            "id": "nl_router",
            "label": "FastAPI Search Router",
            "subtitle": "POST /api/search/nl",
            "kind": "api",
            "group": "Image 2: FastAPI Routers",
            "col": 1,
            "summary": (
                "Validates the HTTP body against NLSearchRequest (extra='forbid', "
                "max 500 chars) and delegates to SearchService."
            ),
            "inputs": ["NLSearchRequest JSON"],
            "outputs": ["NLSearchResponseOut JSON"],
            "rules": ["Plain def route (never async def with PyMySQL)."],
            "files": _files_for(
                modules,
                module_names={
                    "web.backend.routers.search",
                    "web.backend.schemas.nlp",
                },
            ),
        },
        {
            "id": "nl_service",
            "label": "SearchService",
            "subtitle": "Rate Limit • Orchestration • Follow-up",
            "kind": "service",
            "group": "Image 2: FastAPI Services",
            "col": 2,
            "summary": (
                "Enforces the 30 req/min sliding-window rate limit, loads live DB "
                "vocabulary, tries HuggingFaceAdapter first with fallback to "
                "RuleBasedParser + ONNX, merges follow-ups, and logs safely."
            ),
            "inputs": ["NLSearchRequest", "client_key"],
            "outputs": ["Validated SearchParams -> RestaurantFilter"],
            "rules": [
                "Truncates logged queries to 220 chars (QUERY_LOG_MAX_CHARS).",
                "Never imports pymysql directly.",
            ],
            "files": _files_for(
                modules,
                module_names={
                    "web.backend.services.search_service",
                    "web.backend.services.rate_limiter",
                },
            ),
        },
        {
            "id": "nl_vocab",
            "label": "MetaRepository (Vocabulary)",
            "subtitle": "Live DB Countries, Cities & Cuisines",
            "kind": "repo",
            "group": "Image 2: Repositories",
            "col": 2,
            "summary": (
                "Queries live MySQL (ordered by restaurant_count DESC) to produce "
                "a VocabularySnapshot so both the LLM prompt and ONNX matcher "
                "always know what exists in the database."
            ),
            "inputs": ["MySQL countries, cities, locations, cuisines"],
            "outputs": ["VocabularySnapshot"],
            "rules": ["Read-only MYSQL_APP_USER connection."],
            "files": _files_for(
                modules, module_names={"web.backend.repositories.meta_repository"}
            ),
        },
        {
            "id": "nl_llm",
            "label": "Tier 1: HuggingFaceAdapter",
            "subtitle": "Optional Cloud LLM (Qwen3-32B)",
            "kind": "nlp",
            "group": "Constrained NLP Parsers",
            "col": 3,
            "summary": (
                "Sends nl_search_prompt.txt grounded with top-120 cities/cuisines "
                "(temperature=0, 5s timeout, LRU+TTL cache). Strips <think> tags "
                "and validates raw JSON against SearchParams."
            ),
            "inputs": ["User query + VocabularySnapshot"],
            "outputs": ["SearchParams (or raises NLPProviderError -> fallback)"],
            "rules": ["Never generates SQL; strict Pydantic extra='forbid'."],
            "files": [
                *_files_for(modules, module_names={"web.backend.services.nlp_adapter"}),
                {
                    "path": "web/backend/services/prompts/nl_search_prompt.txt",
                    "summary": (
                        "Versioned system prompt constraining LLM output to "
                        "SearchParams JSON."
                    ),
                },
            ],
        },
        {
            "id": "nl_onnx",
            "label": "Tier 2: Rule + ONNX Semantic",
            "subtitle": "all-MiniLM-L6-v2 • Always-On $0",
            "kind": "nlp",
            "group": "Constrained NLP Parsers",
            "col": 3,
            "summary": (
                "Deterministic regex extracts exact locations, cuisines, ratings, "
                "and budgets; pre-baked local ONNX embeddings classify dish "
                "intent, price vibes, and off-topic queries via cosine similarity."
            ),
            "inputs": ["User query + VocabularySnapshot + cuisine_map.csv"],
            "outputs": ["SearchParams"],
            "rules": [
                "Runs 100% locally in-process with zero external API cost.",
                "Rejects off-topic prompts before extracting generic tokens.",
            ],
            "files": _files_for(
                modules,
                module_names={
                    "web.backend.services.hf_semantic_matcher",
                    "web.backend.services.nlp_adapter",
                },
            ),
        },
        {
            "id": "nl_validate",
            "label": "validate_against_vocabulary",
            "subtitle": "Whitelist & Alias Normalization",
            "kind": "service",
            "group": "Validation Gate",
            "col": 4,
            "summary": (
                "Normalizes aliases/synonyms and drops any extracted country, "
                "city, locality, or cuisine not present in our real database. "
                "Sets needs_clarification if nothing valid remains."
            ),
            "inputs": ["Raw SearchParams + full VocabularySnapshot"],
            "outputs": ["Whitelisted SearchParams"],
            "rules": ["Guarantees zero hallucinated filter values reach SQL."],
            "files": _files_for(
                modules, module_names={"web.backend.services.nlp_adapter"}
            ),
        },
        {
            "id": "nl_repo",
            "label": "RestaurantRepository",
            "subtitle": "Parameterized SQL + JSON_TABLE",
            "kind": "repo",
            "group": "Image 2: Repositories",
            "col": 5,
            "summary": (
                "Executes fixed, hand-written parameterized SQL "
                "(_RESTAURANT_SEARCH_SQL) against gold_restaurant_search using "
                "%(name)s placeholders and MySQL JSON_TABLE for cuisines."
            ),
            "inputs": ["RestaurantFilter (from validated SearchParams)"],
            "outputs": ["(list[RestaurantOut], total_count)"],
            "rules": ["Parameterized %(name)s queries only — zero SQL concat."],
            "files": _files_for(
                modules,
                module_names={
                    "web.backend.repositories.restaurant_repository",
                    "web.backend.repositories.db",
                },
            ),
        },
    ]

    edges = [
        {"from": "nl_ui", "to": "nl_router", "label": "HTTP POST"},
        {"from": "nl_router", "to": "nl_service", "label": "NLSearchRequest"},
        {"from": "nl_vocab", "to": "nl_service", "label": "VocabularySnapshot"},
        {"from": "nl_service", "to": "nl_llm", "label": "1. try LLM"},
        {
            "from": "nl_service",
            "to": "nl_onnx",
            "label": "2. fallback ($0)",
            "style": "dashed",
        },
        {"from": "nl_llm", "to": "nl_validate", "label": "SearchParams"},
        {"from": "nl_onnx", "to": "nl_validate", "label": "SearchParams"},
        {"from": "nl_validate", "to": "nl_repo", "label": "RestaurantFilter"},
    ]

    return {
        "id": "nl_search",
        "title": "NL Search & API Flow",
        "description": (
            "How a natural-language prompt moves from Streamlit through "
            "constrained LLM (Large Language Model) / local ONNX (Open Neural "
            "Network Exchange) vector classification into safe parameterized "
            "SQL (Structured Query Language)."
        ),
        "nodes": nodes,
        "edges": edges,
    }


def build_code_ast_view(modules: list[ModuleInfo]) -> dict[str, Any]:
    """Build View 4: Live Auto-Synced Python Module Import DAG from AST."""
    layer_col_map: dict[str, int] = {
        "dags": 0,
        "ingestion": 1,
        "transform": 2,
        "quality": 2,
        "load": 3,
        "routers": 0,
        "services": 1,
        "repositories": 2,
        "schemas": 3,
        "pages": 0,
        "components": 1,
        "core": 4,
    }

    image_rules: dict[str, list[str]] = {
        "pipeline": [
            "MUST NOT import fastapi, streamlit, sqlalchemy, or web.*.",
            "Only pipeline/settings.py may read os.environ or settings.toml.",
        ],
        "backend": [
            "MUST NOT import streamlit, airflow, sqlalchemy, or pipeline.*.",
            "routers/ & services/ MUST NOT import pymysql (repositories/ only).",
            "Only web/backend/settings.py may read os.environ or settings.toml.",
        ],
        "streamlit": [
            "MUST NOT import pymysql, sqlalchemy, pipeline.*, or web.backend.*.",
            "Only api_client.py may import httpx/requests.",
            "Only web/streamlit/settings.py may read os.environ or settings.toml.",
        ],
    }

    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    mod_by_name = {m.module: m for m in modules}

    for mod in modules:
        short_name = mod.module.split(".")[-1]
        nodes.append(
            {
                "id": f"mod_{mod.module}",
                "label": short_name,
                "subtitle": f"{mod.image}/{mod.layer} • {mod.loc} LOC",
                "kind": f"code_{mod.image}",
                "imageKey": mod.image,
                "group": f"{mod.image.title()} • {mod.layer}",
                "col": layer_col_map.get(mod.layer, 3),
                "summary": mod.summary,
                "inputs": [f"Imports: {', '.join(mod.internal_imports) or 'none'}"],
                "outputs": [
                    f"Classes: {', '.join(mod.classes) or 'none'}",
                    f"Functions: {', '.join(mod.functions[:8]) or 'none'}",
                ],
                "externalLibs": mod.external_imports,
                "rules": image_rules.get(mod.image, []),
                "files": [
                    {
                        "path": mod.path,
                        "module": mod.module,
                        "layer": mod.layer,
                        "loc": mod.loc,
                        "summary": mod.summary,
                        "classes": mod.classes,
                        "functions": mod.functions,
                    }
                ],
            }
        )
        for target in mod.internal_imports:
            if target in mod_by_name:
                edges.append(
                    {
                        "from": f"mod_{mod.module}",
                        "to": f"mod_{target}",
                        "label": "imports",
                    }
                )

    return {
        "id": "code_ast",
        "title": "Code Module DAG (Live AST)",
        "description": (
            "Auto-generated from Python AST (Abstract Syntax Tree) imports "
            "across pipeline/, web/backend/, and web/streamlit/. Filter by "
            "Docker image to inspect exact file dependencies and verify zero "
            "cross-image coupling."
        ),
        "nodes": nodes,
        "edges": edges,
    }


GLOSSARY_ENTRIES: tuple[dict[str, str], ...] = (
    {
        "term": "DAG",
        "full_name": "Directed Acyclic Graph",
        "category": "Data & SQL",
        "definition": (
            "A graph of nodes connected by one-way arrows with zero circular "
            "loops, ensuring deterministic execution order and clean layering."
        ),
        "project_usage": (
            "Models our end-to-end production topology, SQL table-to-view "
            "lineage, Apache Airflow pipeline tasks, and Python module imports."
        ),
    },
    {
        "term": "ACA",
        "full_name": "Azure Container Apps",
        "category": "Cloud & Deployment",
        "definition": (
            "Microsoft Azure's serverless container platform supporting HTTP "
            "services and scheduled batch jobs with automatic scaling."
        ),
        "project_usage": (
            "Hosts the FastAPI backend (ca-eatosphere-backend), Streamlit UI "
            "(ca-eatosphere-streamlit), and weekly ETL job (job-eatosphere-etl)."
        ),
    },
    {
        "term": "ACR",
        "full_name": "Azure Container Registry",
        "category": "Cloud & Deployment",
        "definition": (
            "Private Docker container image registry hosted on Microsoft Azure."
        ),
        "project_usage": (
            "Stores the 3 immutable linux/amd64 production images (pipeline, "
            "backend, streamlit) tagged by Git SHA and :latest."
        ),
    },
    {
        "term": "OIDC",
        "full_name": "OpenID Connect",
        "category": "Cloud & Deployment",
        "definition": (
            "An identity authentication protocol allowing short-lived "
            "federated tokens instead of static long-lived passwords or keys."
        ),
        "project_usage": (
            "Used by .github/workflows/build-push-acr.yml so GitHub Actions "
            "authenticates to Azure without storing client secrets."
        ),
    },
    {
        "term": "CI/CD",
        "full_name": "Continuous Integration / Continuous Deployment",
        "category": "Cloud & Deployment",
        "definition": (
            "Automated workflows that test every code change (CI) and build "
            "and roll out production artifacts automatically (CD)."
        ),
        "project_usage": (
            "ci.yml runs ruff, mypy, and pytest on PRs; build-push-acr.yml "
            "builds images to ACR and updates Azure Container Apps on main."
        ),
    },
    {
        "term": "TLS",
        "full_name": "Transport Layer Security",
        "category": "Cloud & Deployment",
        "definition": (
            "Cryptographic protocol encrypting network traffic and verifying "
            "server certificates between clients and servers."
        ),
        "project_usage": (
            "Enforced via ssl.create_default_context() for PyMySQL connections "
            "to Azure MySQL whenever MYSQL_TLS_ENABLED=TRUE."
        ),
    },
    {
        "term": "UID",
        "full_name": "User Identifier (Linux/Container)",
        "category": "Cloud & Deployment",
        "definition": (
            "Numeric operating-system user ID controlling file ownership and "
            "non-root container execution privileges."
        ),
        "project_usage": (
            "pipeline/Dockerfile runs as UID 50000:0 to align with Apache "
            "Airflow; backend and streamlit run as non-root appuser (10001)."
        ),
    },
    {
        "term": "Docker Image",
        "full_name": "Immutable Container Package",
        "category": "Cloud & Deployment",
        "definition": (
            "A self-contained blueprint bundling application code, runtime "
            "(Python 3.12), dependencies, and configuration."
        ),
        "project_usage": (
            "EatoSphere deploys 3 strictly isolated images: pipeline, "
            "web/backend, and web/streamlit."
        ),
    },
    {
        "term": "Azure Blob Storage",
        "full_name": "Azure Object Storage (Bronze Layer)",
        "category": "Cloud & Deployment",
        "definition": (
            "Cloud object storage for unstructured or raw files such as CSV "
            "snapshots and backups."
        ),
        "project_usage": (
            "Stores append-only Bronze raw CSV batches at "
            "<source>/<yyyy-mm-dd>/<batch_id>/<file> with local disk fallback."
        ),
    },
    {
        "term": "ETL",
        "full_name": "Extract, Transform, Load",
        "category": "Data & SQL",
        "definition": (
            "Data engineering pipeline pattern that fetches raw data, cleans "
            "and validates it, and loads it into an analytical database."
        ),
        "project_usage": (
            "Implemented in pipeline/ to ingest Kaggle Zomato CSVs through "
            "Bronze, Silver, and Gold layers on a weekly schedule."
        ),
    },
    {
        "term": "Medallion Architecture",
        "full_name": "Bronze -> Silver -> Gold Data Layers",
        "category": "Data & SQL",
        "definition": (
            "Three-stage data design: Bronze (immutable raw), Silver "
            "(cleaned & normalized), and Gold (serving views & spatial tables)."
        ),
        "project_usage": (
            "Bronze in Azure Blob, Silver in 6 normalized MySQL tables, and "
            "Gold in 5 SQL views plus gold_map_points."
        ),
    },
    {
        "term": "15% Quality Gate",
        "full_name": "Maximum Quarantine Threshold (MAX_QUARANTINE_RATE = 0.15)",
        "category": "Data & SQL",
        "definition": (
            "Automated data-quality circuit breaker that aborts promotion if "
            "too many incoming rows fail validation rules."
        ),
        "project_usage": (
            "If rejected_records / records_read > 0.15, Silver/Gold promotion "
            "stops and pipeline_runs records quality_gate_failed."
        ),
    },
    {
        "term": "SQL",
        "full_name": "Structured Query Language",
        "category": "Data & SQL",
        "definition": (
            "Standard language for defining schemas and querying relational "
            "databases such as MySQL 8.0."
        ),
        "project_usage": (
            "Rebuildable DDL in sql/000..002 and parameterized %(name)s "
            "queries isolated exclusively inside repositories/ and load/."
        ),
    },
    {
        "term": "PK / FK",
        "full_name": "Primary Key / Foreign Key",
        "category": "Data & SQL",
        "definition": (
            "PK uniquely identifies each row in a table; FK enforces "
            "referential integrity pointing to another table's PK."
        ),
        "project_usage": (
            "Links countries -> cities -> locations -> restaurants and "
            "restaurants <-> cuisines via restaurant_cuisines."
        ),
    },
    {
        "term": "SRID 4326",
        "full_name": "Spatial Reference System Identifier 4326 (WGS 84)",
        "category": "Data & SQL",
        "definition": (
            "Standard geographic coordinate system using latitude and "
            "longitude degrees (GPS standard)."
        ),
        "project_usage": (
            "gold_map_points stores POINT SRID 4326 with a SPATIAL INDEX for "
            "fast MBRContains + ST_Distance_Sphere radius filtering."
        ),
    },
    {
        "term": "SQL SECURITY INVOKER",
        "full_name": "MySQL View Privilege Execution Mode",
        "category": "Data & SQL",
        "definition": (
            "Instructs MySQL to evaluate a view using the permissions of the "
            "calling user rather than the view creator."
        ),
        "project_usage": (
            "Applied to all 5 Gold views so MYSQL_APP_USER remains strictly "
            "read-only and portable across Azure MySQL deployments."
        ),
    },
    {
        "term": "SHA-256",
        "full_name": "Secure Hash Algorithm 256-bit",
        "category": "Data & SQL",
        "definition": (
            "Cryptographic hash function producing a deterministic 64-char hex "
            "fingerprint for a file or record."
        ),
        "project_usage": (
            "Detects unchanged Kaggle files (skipped_unchanged) and unchanged "
            "restaurant rows (record_hash) during incremental Silver upserts."
        ),
    },
    {
        "term": "ISO 4217",
        "full_name": "International Organization for Standardization Currency Codes",
        "category": "Data & SQL",
        "definition": (
            "Three-letter standard currency identifiers such as USD, INR, GBP, and AED."
        ),
        "project_usage": (
            "Derived from the countries lookup table (never free-text symbols) "
            "and paired with Decimal USD conversions."
        ),
    },
    {
        "term": "RO / RW",
        "full_name": "Read-Only / Read-Write Database Privileges",
        "category": "Data & SQL",
        "definition": (
            "Least-privilege separation between services that only read data "
            "and jobs permitted to insert or update rows."
        ),
        "project_usage": (
            "FastAPI connects with MYSQL_APP_USER (RO); only the ETL pipeline "
            "connects with MYSQL_PIPELINE_USER (RW)."
        ),
    },
    {
        "term": "REST API",
        "full_name": (
            "Representational State Transfer Application Programming Interface"
        ),
        "category": "Backend, API & NLP",
        "definition": (
            "HTTP-based web service architecture exposing resource endpoints "
            "that exchange structured JSON payloads."
        ),
        "project_usage": (
            "FastAPI exposes /api/restaurants, /api/map/points, /api/search/nl, "
            "/api/meta/*, /api/pipeline/status, and /api/health."
        ),
    },
    {
        "term": "HTTP / HTTPS",
        "full_name": "Hypertext Transfer Protocol (Secure)",
        "category": "Backend, API & NLP",
        "definition": (
            "Request/response protocol used by browsers and services to "
            "communicate over networks (HTTPS adds TLS encryption)."
        ),
        "project_usage": (
            "Streamlit communicates with FastAPI exclusively over HTTP via "
            "web/streamlit/api_client.py."
        ),
    },
    {
        "term": "JSON",
        "full_name": "JavaScript Object Notation",
        "category": "Backend, API & NLP",
        "definition": (
            "Lightweight, human-readable key-value data interchange format."
        ),
        "project_usage": (
            "Used for all FastAPI responses, structured JSON-line logs, "
            "quarantined raw_payload rows, and constrained NLP SearchParams."
        ),
    },
    {
        "term": "Pydantic",
        "full_name": "Python Data Validation & Settings Library",
        "category": "Backend, API & NLP",
        "definition": (
            "Runtime type-checking and schema-validation framework using "
            "Python type annotations."
        ),
        "project_usage": (
            "Enforces strict API schemas (extra='forbid' on SearchParams) and "
            "fail-fast secret/config loading in settings.py."
        ),
    },
    {
        "term": "PyMySQL",
        "full_name": "Pure-Python MySQL Database Driver",
        "category": "Backend, API & NLP",
        "definition": (
            "Lightweight MySQL client library supporting parameterized SQL "
            "execution without an ORM layer."
        ),
        "project_usage": (
            "Used solely inside web/backend/repositories/ and pipeline/load/ "
            "with %(name)s parameter binding to prevent SQL injection."
        ),
    },
    {
        "term": "NLP",
        "full_name": "Natural Language Processing",
        "category": "Backend, API & NLP",
        "definition": (
            "Techniques for converting free-form human text into structured, "
            "machine-usable intent and filters."
        ),
        "project_usage": (
            "Constrained two-tier pipeline turning queries like 'Italian in "
            "Mumbai under $30' into validated SearchParams JSON (never SQL)."
        ),
    },
    {
        "term": "LLM",
        "full_name": "Large Language Model",
        "category": "Backend, API & NLP",
        "definition": (
            "Generative neural language model capable of understanding "
            "nuanced natural-language prompts."
        ),
        "project_usage": (
            "Optional Tier-1 parser (Qwen/Qwen3-32B via Hugging Face "
            "Inference) constrained to JSON output with temperature=0 and 5s timeout."
        ),
    },
    {
        "term": "ONNX",
        "full_name": "Open Neural Network Exchange",
        "category": "Backend, API & NLP",
        "definition": (
            "Portable model format and fast CPU runtime (ONNX Runtime) for "
            "running machine-learning models without heavy frameworks like PyTorch."
        ),
        "project_usage": (
            "Runs sentence-transformers/all-MiniLM-L6-v2 locally inside the "
            "FastAPI container for $0 semantic cuisine, price, and domain matching."
        ),
    },
    {
        "term": "Cosine Similarity",
        "full_name": "Normalized Vector Dot-Product Similarity Score",
        "category": "Backend, API & NLP",
        "definition": (
            "Measures semantic closeness between two unit-length embedding "
            "vectors on a -1 to +1 scale via a single matrix multiplication."
        ),
        "project_usage": (
            "Used in hf_semantic_matcher.py (matrix @ query_vec) with "
            "confidence thresholds and margins to classify cuisines & price tiers."
        ),
    },
    {
        "term": "LRU / TTL Cache",
        "full_name": "Least Recently Used / Time To Live Cache",
        "category": "Backend, API & NLP",
        "definition": (
            "Bounded in-memory cache that evicts the oldest unused entries "
            "(LRU) and expires entries after a fixed duration (TTL)."
        ),
        "project_usage": (
            "Caches parsed HuggingFaceAdapter SearchParams (up to 1,000 "
            "queries, 3,600s TTL) to cut latency and external API calls."
        ),
    },
    {
        "term": "Streamlit",
        "full_name": "Python Interactive Data Web Application Framework",
        "category": "Frontend & Quality",
        "definition": (
            "Framework for building multi-page data dashboards, maps, and "
            "interactive search interfaces purely in Python."
        ),
        "project_usage": (
            "Powers the 7-page Editorial Paper & Ink presentation layer "
            "(web/streamlit/) deployed as Image 3 on port 8501."
        ),
    },
    {
        "term": "AST",
        "full_name": "Abstract Syntax Tree",
        "category": "Frontend & Quality",
        "definition": (
            "Tree representation of Python source code syntax parsed without "
            "executing the code."
        ),
        "project_usage": (
            "Used by tests/test_architecture.py to enforce package import "
            "isolation and by generate_architecture_dag.py to auto-sync the DAG."
        ),
    },
    {
        "term": "CSV",
        "full_name": "Comma-Separated Values",
        "category": "Frontend & Quality",
        "definition": (
            "Plain-text tabular file format storing records with comma delimiters."
        ),
        "project_usage": (
            "Raw Zomato dataset input (zomato.csv) and committed canonical "
            "cuisine mapping table (config/cuisine_map.csv)."
        ),
    },
    {
        "term": "LOC",
        "full_name": "Lines of Code",
        "category": "Frontend & Quality",
        "definition": (
            "Count of source lines in a module, used as a quick size indicator."
        ),
        "project_usage": (
            "Auto-computed for every Python module in the Live AST Code DAG."
        ),
    },
    {
        "term": "Ruff / Mypy / Pytest",
        "full_name": "Python Linter & Formatter / Static Type Checker / Test Runner",
        "category": "Frontend & Quality",
        "definition": (
            "Automated code quality gates enforcing formatting, complexity "
            "bounds, strict type safety, and automated test verification."
        ),
        "project_usage": (
            "Executed on every pull request in .github/workflows/ci.yml "
            "including architecture boundary and Streamlit AppTest smoke tests."
        ),
    },
)


def render_html(payload: dict[str, Any], template_path: Path = TEMPLATE_PATH) -> str:
    """Render the self-contained interactive HTML explorer."""
    template = template_path.read_text(encoding="utf-8")
    data_json = json.dumps(payload, indent=2).replace("</", "<\\/")
    return template.replace("__GRAPH_DATA_JSON__", data_json)


def render_glossary_html(
    generated_at: str,
    template_path: Path = GLOSSARY_TEMPLATE_PATH,
) -> str:
    """Render the standalone searchable glossary HTML page."""
    template = template_path.read_text(encoding="utf-8")
    glossary_payload = {
        "generated_at": generated_at,
        "entries": list(GLOSSARY_ENTRIES),
    }
    data_json = json.dumps(glossary_payload, indent=2).replace("</", "<\\/")
    return template.replace("__GLOSSARY_DATA_JSON__", data_json)


def generate_explorer(
    repo_root: Path = REPO_ROOT,
    output_path: Path = DEFAULT_OUTPUT_PATH,
    glossary_path: Path = DEFAULT_GLOSSARY_PATH,
) -> dict[str, Any]:
    """Scan the repository and write the interactive DAG and glossary HTML."""
    modules = scan_python_modules(repo_root)
    sql_entities = scan_sql_lineage(repo_root)
    dockerfiles = {
        key: scan_dockerfile(repo_root / path.relative_to(REPO_ROOT))
        for key, path in DOCKERFILE_MAP.items()
    }
    generated_at = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")

    payload: dict[str, Any] = {
        "generated_at": generated_at,
        "stats": {
            "docker_images": len(dockerfiles),
            "python_modules": len(modules),
            "sql_entities": len(sql_entities),
            "glossary_entries": len(GLOSSARY_ENTRIES),
        },
        "views": [
            build_production_view(modules, dockerfiles),
            build_etl_sql_view(modules, sql_entities),
            build_nl_search_view(modules),
            build_code_ast_view(modules),
        ],
        "modules": [asdict(m) for m in modules],
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(render_html(payload), encoding="utf-8", newline="\n")
    glossary_path.parent.mkdir(parents=True, exist_ok=True)
    glossary_path.write_text(
        render_glossary_html(generated_at), encoding="utf-8", newline="\n"
    )
    return payload


def main() -> None:
    """CLI entrypoint for regenerating docs/architecture-explorer.html & glossary."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    payload = generate_explorer()
    stats = payload["stats"]
    logger.info(
        "Generated %s & %s (%d images, %d modules, %d SQL entities, %d glossary terms)",
        DEFAULT_OUTPUT_PATH.relative_to(REPO_ROOT).as_posix(),
        DEFAULT_GLOSSARY_PATH.relative_to(REPO_ROOT).as_posix(),
        stats["docker_images"],
        stats["python_modules"],
        stats["sql_entities"],
        stats["glossary_entries"],
    )


if __name__ == "__main__":
    main()
