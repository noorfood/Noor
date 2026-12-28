"""OpenAPI 3.1 schema built from the registry (drf-spectacular equivalent for
the plain-Django build; if DRF is adopted, generate from views instead and
diff against this file).

Retired operations stay in the registry only so they can answer
410 Gone; they are marked ``deprecated`` here with a 410 response:
signing/PIN/password-reentry (signing_removed), commission
approve/pay and statement writes (commission_retained_at_sale —
commission is retained by the seller at sale), and machines
(machines_removed). Commission statement history reads stay live.
"""
from .registry import ENDPOINTS

ERROR = {"type": "object", "properties": {
    "code": {"type": "string"}, "message": {"type": "string"},
    "fields": {"type": "object", "additionalProperties": {"type": "array", "items": {"type": "string"}}},
    "request_id": {"type": "string"}}}


def _gone_code(ep):
    """Stable 410 code for retired operations, else None."""
    path, method = ep["path"], ep["method"]
    if path.startswith(("/api/v1/auth/signing/", "/api/v1/auth/pin/")) \
            or path == "/api/v1/auth/password/reentry/":
        return "signing_removed"
    if ep.get("resource") == "machines" or path.startswith("/api/v1/machines"):
        return "machines_removed"
    if path in ("/api/v1/commissions/approve/", "/api/v1/commissions/pay/"):
        return "commission_retained_at_sale"
    if path.startswith("/api/v1/commissions/statements") and method != "GET":
        return "commission_retained_at_sale"
    return None


def build_schema():
    paths = {}
    gone = 0
    for ep in ENDPOINTS:
        params = [{"name": p.strip("{}"), "in": "path", "required": True,
                   "schema": {"type": "string"}}
                  for p in ep["path"].split("/") if p.startswith("{")]
        code = _gone_code(ep)
        summary = f"{ep['group']} — {ep['kind']}" + (
            f" — bound to {ep['model']}" if ep["model"] else " — generic record")
        if code:
            gone += 1
            summary = f"RETIRED (410 {code}) — {summary}"
        op = {"operationId": (ep["method"] + ep["path"]).replace("/", "_").strip("_"),
              "summary": summary,
              "tags": [ep["group"]], "parameters": params,
              "x-roles": list(ep["roles"]),
              "responses": {"200": {"description": "OK"}, "201": {"description": "Created"},
                            "401": {"description": "Unauthenticated", "content": {"application/json": {"schema": ERROR}}},
                            "403": {"description": "Forbidden role", "content": {"application/json": {"schema": ERROR}}},
                            "404": {"description": "Not found", "content": {"application/json": {"schema": ERROR}}},
                            "409": {"description": "Conflict / idempotency", "content": {"application/json": {"schema": ERROR}}},
                            "422": {"description": "Rule violation", "content": {"application/json": {"schema": ERROR}}}}}
        if code:
            op["deprecated"] = True
            op["responses"]["410"] = {
                "description": f"Gone — retired operation ({code}); "
                               "error shape {code, message, fields, request_id}",
                "content": {"application/json": {"schema": ERROR}}}
        if not ep["public"]:
            op["security"] = [{"bearerAuth": []}]
        if ep["method"] in ("POST", "PUT", "PATCH"):
            op["parameters"] = params + [
                {"name": "Idempotency-Key", "in": "header", "required": False, "schema": {"type": "string"}},
                {"name": "X-Device-Id", "in": "header", "required": False, "schema": {"type": "string"}}]
            op["requestBody"] = {"content": {"application/json": {"schema": {"type": "object"}}}}
        paths.setdefault(ep["path"], {})[ep["method"].lower()] = op
    return {"openapi": "3.1.0",
            "info": {"title": "Noor Foods API", "version": "2.0.0",
                     "description": (
                         f"{len(ENDPOINTS)} registry operations "
                         f"({len(paths)} paths), including {gone} retired "
                         "operations fenced 410 Gone (signing/PIN, "
                         "commission approve/pay, machines). Current "
                         "rules: docs/CURRENT_RULES.md — no slide/PIN/"
                         "thumbprint signing (thumbprint login-only, "
                         "device-side), retained commission, locked "
                         "packaging flour, Pending/Waiting custody, "
                         "General Manager records direct sales and "
                         "expenses and verifies warehouse deliveries; "
                         "Managing Director reads/approves. Receipt "
                         "{code}; POST+PUT /targets/.")},
            "servers": [{"url": "/"}],
            "components": {"securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}}},
            "paths": paths}
