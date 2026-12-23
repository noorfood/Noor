"""URLconf generated from registry.ENDPOINTS: every approved endpoint routes.
Include in project urls as: path('', include('api_v1.urls'))  (paths are absolute,
including /health/ outside /api/v1/ per brief 10.10)."""
import re
from django.urls import path
from django.views.decorators.csrf import csrf_exempt
from .registry import ENDPOINTS
from .views import dispatch

urlpatterns = []
_seen = {}
for ep in ENDPOINTS:
    route = ep["path"].lstrip("/")
    route = re.sub(r"\{(id|sale|stage|code|ref)\}", r"<str:\1>", route)
    name = re.sub(r"[^a-z0-9]+", "_", (ep["method"] + "_" + ep["path"]).lower()).strip("_")
    # same path, different methods share one route; dispatch checks method.
    # Register once per path with a method->endpoint map via closure list.
    _seen.setdefault(route, []).append(ep)

# Literal routes (staff/directory/) must win over parameter routes (staff/<id>/).
for route, eps in sorted(_seen.items(), key=lambda kv: (kv[0].count('<'), -len(kv[0]))):
    def make_view(eps=eps):
        def view(request, **params):
            for ep in eps:
                if ep["method"] == request.method:
                    return dispatch(request, ep, **params)
            return dispatch(request, eps[0], **params)  # 405 with structured error
        return csrf_exempt(view)
    name = re.sub(r"[^a-z0-9]+", "_", route.lower()).strip("_")
    urlpatterns.append(path(route, make_view(), name=name))
