"""OpenAPI 3.1 schema built from the registry (drf-spectacular equivalent for
the plain-Django build; if DRF is adopted, generate from views instead and
diff against this file)."""
from .registry import ENDPOINTS

ERROR = {"type": "object", "properties": {
    "code": {"type": "string"}, "message": {"type": "string"},
    "fields": {"type": "object", "additionalProperties": {"type": "array", "items": {"type": "string"}}},
    "request_id": {"type": "string"}}}


def build_schema():
    paths = {}
    for ep in ENDPOINTS:
        params = [{"name": p.strip("{}"), "in": "path", "required": True,
                   "schema": {"type": "string"}}
                  for p in ep["path"].split("/") if p.startswith("{")]
        op = {"operationId": (ep["method"] + ep["path"]).replace("/", "_").strip("_"),
              "summary": f"{ep['group']} — {ep['kind']}" + (f" — bound to {ep['model']}" if ep["model"] else " — generic record"),
              "tags": [ep["group"]], "parameters": params,
              "responses": {"200": {"description": "OK"}, "201": {"description": "Created"},
                            "401": {"description": "Unauthenticated", "content": {"application/json": {"schema": ERROR}}},
                            "403": {"description": "Forbidden role", "content": {"application/json": {"schema": ERROR}}},
                            "404": {"description": "Not found", "content": {"application/json": {"schema": ERROR}}},
                            "409": {"description": "Conflict / idempotency", "content": {"application/json": {"schema": ERROR}}},
                            "422": {"description": "Rule violation", "content": {"application/json": {"schema": ERROR}}}}}
        if not ep["public"]:
            op["security"] = [{"bearerAuth": []}]
        if ep["method"] in ("POST", "PUT", "PATCH"):
            op["parameters"] = params + [
                {"name": "Idempotency-Key", "in": "header", "required": False, "schema": {"type": "string"}},
                {"name": "X-Device-Id", "in": "header", "required": False, "schema": {"type": "string"}},
                {"name": "X-Signature-Method", "in": "header", "required": False,
                 "schema": {"type": "string", "enum": ["fingerprint", "pin", "password"]}}]
            op["requestBody"] = {"content": {"application/json": {"schema": {"type": "object"}}}}
        paths.setdefault(ep["path"], {})[ep["method"].lower()] = op
    return {"openapi": "3.1.0",
            "info": {"title": "Noor Foods API", "version": "2.0.0",
                     "description": f"{len(ENDPOINTS)} operations. Receipt {{code}}; POST+PUT /targets/. v2 adds G1-G14 gap endpoints (see docs/API_V2_GAPS.md)."},
            "servers": [{"url": "/"}],
            "components": {"securitySchemes": {"bearerAuth": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}}},
            "paths": paths}
