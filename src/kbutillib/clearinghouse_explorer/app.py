"""Web and command-line entry points for the read-only Clearinghouse Explorer."""

import argparse
from contextlib import asynccontextmanager
from dataclasses import asdict
import json
import logging
import os
from pathlib import Path
from urllib.parse import quote, urlencode

from ..domains.kbase.berdl import clearinghouse_schema as schema
from ..domains.kbase.berdl.clearinghouse_reader import (
    BerdlAuthError,
    BerdlDeadlineExceeded,
    BerdlForbidden,
    BerdlTransportError,
    ClearinghouseReader,
    CursorNotAdvancing,
    ScanBudgetExceeded,
    TableMissing,
)
from ..domains.kbase.berdl.tokens import NoTokenAvailableError
from ..koros_arc_store import CONTRACT_VERSION
from . import APP_ID, checks, search, views
from .state import CheckJobs, DEFAULT_STATE_PATH, State, check_router

_LOG = logging.getLogger(__name__)
_ASSETS = Path(__file__).parent
_ADVISORY_CHECKS = {"alias-orphans", "layout", "method-partitions", "method-spec-drift", "null-rates"}
DEFAULT_TIMEOUT_S = 30


def positive_seconds(value):
    seconds = float(value)
    if not seconds > 0 or seconds == float("inf"):
        raise argparse.ArgumentTypeError("expected a positive number of seconds")
    return seconds


def resolve_state_path(path=None):
    return Path(path or os.getenv("CLEARINGHOUSE_EXPLORER_STATE_PATH") or DEFAULT_STATE_PATH).expanduser()


def error_payload(exc):
    if isinstance(exc, ScanBudgetExceeded):
        if exc.est_bytes is None:
            message = (
                f"Scan estimate unavailable for {exc.table}; budget {exc.budget / 1e9:g} GB; "
                "run it in-pod or as a check"
            )
        else:
            message = (
                f"this lookup would scan {exc.est_bytes / 1e9:g} GB of {exc.table}; "
                f"budget {exc.budget / 1e9:g} GB; run it in-pod or as a check"
            )
        status, code = "refused", None
    elif isinstance(exc, (BerdlAuthError, NoTokenAvailableError)):
        status, code = "auth", 401
        message = f"A BERDL token is required to read {schema.CLEARINGHOUSE_NAMESPACE}: {exc}"
    elif isinstance(exc, BerdlForbidden):
        status, code = "forbidden", 403
        message = f"The BERDL token cannot read {schema.CLEARINGHOUSE_NAMESPACE}: {exc}"
    elif isinstance(exc, BerdlDeadlineExceeded):
        status, code, message = "timeout", exc.status, str(exc)
    else:
        status, code, message = "error", getattr(exc, "status", None), str(exc)
    return status, {"type": type(exc).__name__, "http_status": code, "message": message}


def render_data(reader, load):
    section = None
    data = {"rows": [], "cursor": None, "error": None}
    try:
        with reader.section() as section:
            data.update(load())
        data.setdefault("status", "ok" if data["rows"] else "empty")
    except (
        BerdlTransportError, NoTokenAvailableError, ScanBudgetExceeded,
        TableMissing, ValueError, CursorNotAdvancing,
    ) as exc:
        data["status"], data["error"] = error_payload(exc)
        if isinstance(exc, ScanBudgetExceeded) and section is not None:
            section.estimate = exc.est_bytes
            if section.cost_class == "metadata":
                section.cost_class = "scan"
    except Exception:
        _LOG.exception("Explorer section failed")
        data["status"], data["error"] = error_payload(RuntimeError("Section could not load"))
    data["plan"] = {
        "cost_class": section.cost_class if section else "metadata",
        "est_bytes": section.estimate if section else None,
        "budget": reader.scan_budget_bytes,
        "locus": "off-pod" if reader.off_pod else "in-pod",
    }
    return data


def build_app(*, capability=None, reader=None, state_path=None, root_path="",
              budget_bytes=None, timeout_s=DEFAULT_TIMEOUT_S):
    from fastapi import FastAPI, HTTPException, Request
    from fastapi.encoders import jsonable_encoder
    from fastapi.responses import HTMLResponse, JSONResponse
    from fastapi.staticfiles import StaticFiles
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    # Reader construction detects locus. It does not resolve a transport or credentials.
    reader = reader if reader is not None else ClearinghouseReader(
        capability, scan_budget_bytes=budget_bytes, timeout_s=timeout_s,
    )
    state_path = resolve_state_path(state_path)
    state = State(state_path, spark_jobs=True)
    jobs = CheckJobs(state)

    @asynccontextmanager
    async def lifespan(_app):
        try:
            yield
        finally:
            jobs.close()
            # Idle Trino connections the reader pooled across requests.
            reader.close()

    # Starlette needs a prefix without a final slash to route requests that
    # arrive with that prefix. url() adds the slash back for the home URL.
    root_path = root_path.rstrip("/")
    app = FastAPI(title="Clearinghouse Explorer", root_path=root_path, lifespan=lifespan)
    app.include_router(check_router(state, reader, jobs=jobs))
    app.mount("/static", StaticFiles(directory=_ASSETS / "static"), name="static")
    templates = Environment(
        loader=FileSystemLoader(_ASSETS / "templates"), autoescape=select_autoescape(),
    )

    def url(*parts, **query):
        path = "/".join(quote(str(part), safe="") for part in parts)
        return f"{root_path}/{path}" + (f"?{urlencode(query)}" if query else "")

    def response(template, request, data, status_code=200):
        if request.scope["route"].path.startswith("/api"):
            return JSONResponse(jsonable_encoder(data), status_code=status_code)
        return HTMLResponse(
            templates.get_template(template).render(**data, url=url, pretty=pretty),
            status_code=status_code,
        )

    def twin(path):
        def register(endpoint):
            app.add_api_route(path, endpoint, methods=["GET"], response_class=HTMLResponse)
            app.add_api_route("/api" + path, endpoint, methods=["GET"], response_class=JSONResponse)
            return endpoint
        return register

    def spec(title, *parts, **query):
        return {"title": title, "url": url(*parts, **query), "api_url": url("api", *parts, **query)}

    def page(request, title, *, sections=(), primary=None, status_code=200, **extra):
        return response("page.html", request, {
            "title": title, "sections": list(sections), "primary": primary, **extra,
        }, status_code)

    def fragment(request, title, load, **extra):
        data = render_data(reader, load)
        if request.scope["route"].path.startswith("/api"):
            return JSONResponse(jsonable_encoder(data))
        return response("fragment.html", request, {"title": title, "data": data, **extra})

    def require_table(table):
        if table not in checks.TABLE_COLUMNS:
            raise HTTPException(404, "Unknown clearinghouse table")

    def require_type(kind):
        if kind not in schema.ENTITY_TYPES:
            raise HTTPException(404, "Unknown entity type")

    @app.get("/health")
    def health():
        return {"status": "ok", "id": APP_ID, "contract_version": CONTRACT_VERSION}

    @twin("/")
    def home(request: Request):
        sections = [
            spec("Inventory", "frag", "inventory"),
            *(spec(table, "frag", "table", table, "overview") for table in checks.TABLES),
        ]
        return page(request, "Clearinghouse Explorer", sections=sections, entity_types=schema.ENTITY_TYPES)

    @twin("/frag/inventory")
    def inventory(request: Request):
        return fragment(request, "Inventory", lambda: {"rows": [
            {"table": table, "catalog": status}
            for table, status in reader.inventory().items()
        ]})

    def identity(kind, digest):
        return render_data(reader, lambda: {"rows": views.entity_rows(reader, kind, "entity", digest)})

    def type_probes(kind, digest):
        probes = []
        try:
            with reader.section():
                for other in schema.ENTITY_TYPES:
                    if other == kind:
                        continue
                    found = identity(other, digest)
                    probes.append({
                        "table": schema.table_name(other, "entity"),
                        "status": "found" if found["rows"] else found["status"],
                        "error": found["error"],
                        "route": url("entity", other, digest) if found["rows"] else None,
                    })
        except BerdlDeadlineExceeded:
            # The individual probes already recorded their timeout states.
            pass
        return probes

    @twin("/entity/{type}/{hash}")
    def entity(request: Request, type: str, hash: str):
        require_type(type)
        primary = identity(type, hash)
        title = f"{type.replace('_', ' ').title()} {hash}"
        if primary["status"] == "empty":
            probes = [{"table": schema.table_name(type, "entity"), "status": "empty"},
                      *type_probes(type, hash)]
            return page(request, "Entity not found", primary=primary, probes=probes,
                        status_code=404)
        sections = [
            spec(label, "frag", "entity", type, hash, name)
            for name, label in (
                ("content", "Content"), ("aliases", "Aliases"), ("results", "Current results"),
                ("checks", "Computed checks"), ("types", "Type ambiguity"),
            )
        ]
        if type == "genome":
            sections.append(spec("Genes by occurrence", "frag", "entity", type, hash, "genes"))
        for table, direction in views.edge_sections(type):
            if type == "genome" and table == schema.GENE_X_GENOME:
                continue
            sections.append(spec(table, "edges", table, hash, direction=direction))
        return page(request, title, sections=sections if primary["rows"] else (), primary=primary)

    @twin("/frag/entity/{type}/{hash}/{section}")
    def entity_fragment(request: Request, type: str, hash: str, section: str,
                        history: bool = False, offset: int = 0):
        require_type(type)
        titles = {
            "content": "Content", "aliases": "Aliases", "results": "Current results",
            "checks": "Computed checks", "types": "Type ambiguity", "genes": "Genes by occurrence",
        }
        if section not in titles or (section == "genes" and type != "genome"):
            raise HTTPException(404, "Unknown entity section")

        def load():
            if section == "content":
                row = reader.entity(type, hash)
                return {"rows": [row] if row else []}
            if section == "aliases":
                return {
                    "rows": reader.aliases(type, hash, history=history),
                    "toggle": url("frag", "entity", type, hash, section, history=str(not history).lower()),
                    "toggle_label": "Show current aliases" if history else "Show alias history",
                }
            if section == "results":
                return {"rows": views.current_results(reader, type, hash)}
            if section == "checks":
                return {"rows": views.computed_checks(reader, type, hash)}
            if section == "types":
                rows = type_probes(type, hash)
                return {"rows": [row for row in rows if row["status"] != "empty"],
                        "finding": "Hash found in multiple entity tables" if
                        any(row["status"] == "found" for row in rows) else None}

            if offset < 0 or offset >= 20_000 or offset % 100:
                raise ValueError("Invalid occurrence page offset")
            rows, methods, capped, issues, cursor = views.genome_grid(reader, hash, offset)
            data = {"rows": rows, "methods": methods, "capped": capped, "cursor": cursor,
                    "issues": [error_payload(issue)[1] for issue in issues]}
            if issues and not rows:
                data["status"], data["error"] = error_payload(issues[0])
            if cursor:
                data["next_url"] = url("frag", "entity", type, hash, section, offset=cursor)
            if offset:
                data["previous_url"] = url("frag", "entity", type, hash, section, offset=offset - 100)
            return data

        return fragment(request, titles[section], load, entity_type=type, grid=section == "genes")

    @twin("/edges/{table}/{hash}")
    def edges(request: Request, table: str, hash: str, direction: str = "out", after: str = None):
        if table not in schema.JOIN_TABLES:
            raise HTTPException(404, "Unknown join table")

        def load():
            rows, cursor = views.edge_page(reader, table, hash, direction, after)
            return {
                "rows": rows, "cursor": cursor,
                "next_url": url("edges", table, hash, direction=direction, after=cursor) if cursor else None,
                "counts_url": url("frag", "edge-counts", table, hash, direction=direction),
            }

        return fragment(request, table, load, endpoints=schema.JOIN_TABLE_ENDPOINTS[table],
                        counts_url=url("frag", "edge-counts", table, hash, direction=direction))

    @twin("/frag/edge-counts/{table}/{hash}")
    def edge_counts(request: Request, table: str, hash: str, direction: str = "out"):
        if table not in schema.JOIN_TABLES:
            raise HTTPException(404, "Unknown join table")
        return fragment(request, "Edge counts by method", lambda: {"rows": [
            {"method_name": name, "count": count}
            for name, count in reader.edge_counts(table, hash, direction).items()
        ]})

    @twin("/methods")
    def methods(request: Request):
        primary = render_data(reader, lambda: {"rows": reader.methods()})
        return page(request, "Methods", primary=primary)

    @twin("/method/{name:path}")
    def method(request: Request, name: str):
        def load():
            row = reader.method(name)
            return {"rows": [row] if row else []}

        primary = render_data(reader, load)
        if primary["status"] == "empty":
            return page(request, "Method not found", primary=primary, status_code=404)
        sections = []
        if primary["rows"]:
            digest = primary["rows"][0]["parameter_set_hash"]
            if digest:
                sections.append(spec("Parameter set", "frag", "parameter-set", digest))
            for table in schema.JOIN_TABLES:
                for part, label in (("counts", "Partition count"), ("sample", "Random sample"),
                                    ("batches", "Edge batches")):
                    sections.append(spec(f"{table} · {label}", "frag", "method", table, part, name))
        return page(request, f"Method {name}", primary=primary, sections=sections)

    @twin("/frag/method/{table}/{section}/{name:path}")
    def method_fragment(request: Request, table: str, section: str, name: str):
        if table not in schema.JOIN_TABLES or section not in {"counts", "sample", "batches"}:
            raise HTTPException(404, "Unknown method section")

        def load():
            if section == "batches":
                return {"rows": reader.method_batches(table, name)}
            partitions = reader.partitions(table)
            matching = [row for row in partitions
                        if (row.get("partition") or {}).get("method_name") == name]
            if section == "counts":
                return {"rows": [{"table": table, "count": sum(row["record_count"] for row in matching)}]}
            if not matching:
                return {"rows": []}
            sample = reader.sample(table, where={"method_name": name})
            return {"rows": views.label_edges(reader, table, sample.rows, ("subject_hash", "object_hash")),
                    "shortfall": sample.shortfall}

        return fragment(request, f"{table} · {section}", load,
                        endpoints=schema.JOIN_TABLE_ENDPOINTS[table] if section == "sample" else None)

    def parameter_data(digest=None, after=None):
        filters = {"parameter_set_hash": digest} if digest is not None else None
        rows = reader.table_rows(schema.PARAMETER_SET_TABLE, where=filters, after=after)
        return {"rows": [views.parameter_row(row) for row in rows.rows],
                "cursor": rows.next_cursor,
                "next_url": url("parameter-sets", after=rows.next_cursor) if rows.next_cursor else None}

    @twin("/parameter-sets")
    def parameter_sets(request: Request, after: str = None):
        return page(request, "Parameter sets", primary=render_data(reader, lambda: parameter_data(after=after)))

    @twin("/parameter-set/{hash}")
    def parameter_set(request: Request, hash: str):
        primary = render_data(reader, lambda: parameter_data(hash))
        missing = primary["status"] == "empty"
        return page(request, "Parameter set not found" if missing else f"Parameter set {hash}",
                    primary=primary, status_code=404 if missing else 200)

    @twin("/frag/parameter-set/{hash}")
    def parameter_fragment(request: Request, hash: str):
        return fragment(request, "Parameter set", lambda: parameter_data(hash))

    @twin("/table/{name}")
    def table(request: Request, name: str):
        require_table(name)
        return page(request, name, sections=[
            spec(label, "frag", "table", name, section)
            for section, label in (
                ("overview", "Overview and badge"), ("schema", "Declared and actual columns"),
                ("layout", "Storage layout"), ("partitions", "Partitions"), ("snapshots", "Snapshots"),
                ("sample", "Random sample"), ("rows", "Browse rows"),
            )
        ])

    @twin("/frag/table/{name}/{section}")
    def table_fragment(request: Request, name: str, section: str, after: str = None):
        require_table(name)

        def load():
            if section == "overview":
                baseline = state.latest_baseline()
                badge = state.table_badge(name, reader)
                snapshots = reader.snapshots(name, limit=1)
                data = {
                    "rows": [{"table": name, "last_snapshot": snapshots[0]["committed_at"] if snapshots else None}],
                    "badge": badge,
                }
                try:
                    totals = reader.file_totals(name)
                except BerdlTransportError as exc:
                    data["status"], data["error"] = error_payload(exc)
                    return data
                count = totals["record_count"]
                if count is None and totals["file_count"] == 0:
                    count = 0
                prior = baseline.counts.get(name) if baseline else None
                data["rows"][0].update(
                    totals, record_count=count, baseline=baseline.name if baseline else None,
                    baseline_count=prior, delta=count - prior if count is not None and prior is not None else None,
                )
                return data
            if section == "schema":
                actual = {
                    row.get("Column", row.get("col_name")): row.get("Type", row.get("data_type"))
                    for row in reader.describe(name)
                }
                declared = checks.TABLE_COLUMNS[name]
                return {"rows": [
                    {"column": column, "declared": declared.get(column), "actual": actual.get(column),
                     "differs": checks._column_type(declared.get(column) or "") !=
                     checks._column_type(actual.get(column) or "")}
                    for column in dict.fromkeys([*declared, *actual])
                ]}
            if section == "layout":
                layout = reader.layout(name)
                return {"rows": [{"partition_columns": layout.partition_columns,
                                  "bucket_columns": layout.bucket_columns,
                                  "sort_columns": layout.sort_columns, "bloom_columns": layout.bloom_columns}]}
            if section == "partitions":
                return {"rows": reader.partitions(name)}
            if section == "snapshots":
                return {"rows": reader.snapshots(name)}
            if section == "sample":
                sample = reader.sample(name)
                return {"rows": sample.rows, "shortfall": sample.shortfall}
            rows = reader.table_rows(name, after=after)
            return {"rows": rows.rows, "cursor": rows.next_cursor,
                    "next_url": url("frag", "table", name, "rows", after=rows.next_cursor)
                    if rows.next_cursor else None}

        if section not in {"overview", "schema", "layout", "partitions", "snapshots", "sample", "rows"}:
            raise HTTPException(404, "Unknown table section")
        return fragment(request, f"{name} · {section}", load, table_name=name,
                        endpoints=schema.JOIN_TABLE_ENDPOINTS.get(name) if section in {"sample", "rows"} else None)

    @twin("/batch/{ingest_batch_id:path}")
    def batch(request: Request, ingest_batch_id: str):
        return page(request, f"Batch {ingest_batch_id}", sections=[
            spec(table, "frag", "batch", table, ingest_batch_id) for table in checks.TABLES
        ], manual=True)

    @twin("/frag/batch/{table}/{batch_id:path}")
    def batch_fragment(request: Request, table: str, batch_id: str):
        require_table(table)
        return fragment(request, table, lambda: {"rows": [
            {"table": table, "count": reader.batch_count(table, batch_id)}
        ]})

    @twin("/integrity")
    def integrity(request: Request):
        structural, advisory = [], []
        for check_id in checks.CHECKS:
            result = state.latest_result(check_id)
            is_advisory = check_id in _ADVISORY_CHECKS or (result is not None and result.status == "advisory")
            (advisory if is_advisory else structural).append(spec(check_id, "frag", "check", check_id))
        return page(request, "Integrity", sections=structural, advisory=advisory)

    def check_data(id):
        return {"rows": [views.check_row(state, reader, id)]}

    @twin("/check/{id}")
    def check(request: Request, id: str):
        if id not in checks.CHECKS:
            raise HTTPException(404, "Unknown check")
        return page(request, id, primary=render_data(reader, lambda: check_data(id)),
                    check_id=id if checks.CHECKS[id].cost_class == "scan" else None)

    @twin("/frag/check/{id}")
    def check_fragment(request: Request, id: str):
        if id not in checks.CHECKS:
            raise HTTPException(404, "Unknown check")
        return fragment(request, id, lambda: check_data(id),
                        check_id=id if checks.CHECKS[id].cost_class == "scan" else None)

    def search_data(q):
        hits = search.search(reader, q, state_path=state_path)
        return {
            "rows": [
                {"match_route": hit.route, "label": hit.label, "detail": hit.detail,
                 "entity_type": hit.entity_type, "entity_hash": hit.entity_hash,
                 "route": url("entity", hit.entity_type, hit.entity_hash) if hit.entity_hash else None}
                for hit in hits
            ],
            "truncated": hits.truncated, "skipped_tables": hits.skipped_tables,
        }

    @twin("/search")
    def search_page(request: Request, q: str = ""):
        sections = [spec("Text index", "frag", "index")]
        primary = None
        if request.scope["route"].path.startswith("/api"):
            primary = render_data(reader, lambda: search_data(q))
        else:
            sections.append(spec("Search results", "frag", "search", q=q))
        return page(request, "Search", q=q, primary=primary, sections=sections)

    @twin("/frag/search")
    def search_fragment(request: Request, q: str = ""):
        return fragment(request, "Search results", lambda: search_data(q))

    @twin("/frag/index")
    def index_fragment(request: Request):
        def load():
            status = search.index_status(reader, state_path=state_path)
            return {"rows": [{**asdict(status), "stale": status.stale}]}

        return fragment(request, "Text index", load)

    return app


def pretty(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return value
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


def main(argv=None):
    parser = argparse.ArgumentParser(prog=APP_ID)
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve")
    serve.add_argument("--port", type=int, required=True)
    serve.add_argument("--root-path", default="")
    serve.add_argument("--no-king", action="store_true")
    serve.add_argument("--budget-bytes", type=int)
    serve.add_argument(
        "--timeout-s", type=positive_seconds,
        default=os.getenv("CLEARINGHOUSE_EXPLORER_TIMEOUT_S", DEFAULT_TIMEOUT_S),
        help="Deadline for each page section in seconds (default 30, or "
             "CLEARINGHOUSE_EXPLORER_TIMEOUT_S).",
    )
    serve.add_argument("--apps-dir", type=Path)
    check = commands.add_parser("check")
    check_commands = check.add_subparsers(dest="action", required=True)
    check_commands.add_parser("run").add_argument("id", choices=[*checks.CHECKS, "all"])
    index = commands.add_parser("index")
    index.add_argument("action", choices=["build", "status"])
    baseline = commands.add_parser("baseline")
    baseline_commands = baseline.add_subparsers(dest="action", required=True)
    baseline_import = baseline_commands.add_parser("import")
    baseline_import.add_argument("name")
    baseline_import.add_argument("file", type=Path)
    baseline_commands.add_parser("capture").add_argument("name")
    args = parser.parse_args(argv)

    if args.command == "serve":
        from ..models_and_analyses.app import require_kind_contract
        from .kind_manifest import register_manifest

        require_kind_contract()
        if not args.no_king:
            register_manifest(apps_dir=args.apps_dir)
        try:
            import uvicorn

            app = build_app(root_path=args.root_path, budget_bytes=args.budget_bytes,
                            timeout_s=args.timeout_s)
        except ImportError as exc:
            parser.exit(1, f"{exc}. Install with pip install -e '.[api]'.\n")
        uvicorn.run(app, host="127.0.0.1", port=args.port, proxy_headers=False)
        return

    path = resolve_state_path()
    try:
        if args.command == "baseline" and args.action == "import":
            result = State(path).baseline_import(args.name, args.file)
        else:
            reader = ClearinghouseReader()
            if args.command == "baseline":
                result = State(path).baseline_capture(args.name, reader)
            elif args.command == "index":
                operation = search.build_index if args.action == "build" else search.index_status
                result = operation(reader, state_path=path)
            else:
                state = State(path, spark_jobs=True)
                ids = checks.CHECKS if args.id == "all" else (args.id,)
                results = [asdict(state.run(id, reader)) for id in ids]
                print(pretty(results if args.id == "all" else results[0]))
                if any(row["status"] in {"fail", "error"} for row in results):
                    raise SystemExit(1)
                return
        print(pretty(asdict(result)))
    except (RuntimeError, ValueError, OSError) as exc:
        parser.exit(1, f"{error_payload(exc)[1]['message']}\n")


if __name__ == "__main__":
    main()
