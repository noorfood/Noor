"""Factory reset (owner 2026-12-26): MD wipes the database for fresh records.

POST /api/v1/factory-reset/ with {"confirm": "RESET", "password": "<MD pw>"}.

Everything operational is deleted: all records/stock/money/prices/configs/
master data/notifications/tokens/sessions/audit and every staff account.
The ONLY survivor is the requesting MD's own account row (username,
password hash and role untouched), so the MD can sign straight back in.
Schema and migrations are preserved; Django's content-type/permission
infrastructure rows are kept (they are schema, not factory data). After
the wipe one fresh audit entry (factory_reset) is written as the first
record of the new database.

The wipe runs in one transaction: any failure rolls everything back and
nothing is deleted. Stored attachment files are removed on commit
(best effort; database rows are the source of truth).
"""
import logging

from django.apps import apps
from django.db import IntegrityError, transaction
from django.db.models import FileField
from django.db.models.deletion import ProtectedError

_log = logging.getLogger(__name__)

# Schema infrastructure, not factory data: deleting these would break the
# admin/permissions machinery and they are recreated only by migrations.
_KEEP_MODELS = {("contenttypes", "contenttype"), ("auth", "permission")}


def _models_to_wipe():
    return [m for m in apps.get_models(include_auto_created=True)
            if (m._meta.app_label, m._meta.model_name) not in _KEEP_MODELS]


def _collect_files(models):
    """(storage, name) for every stored file, deleted after commit."""
    files = []
    for model in models:
        file_fields = [f for f in model._meta.get_fields()
                       if isinstance(f, FileField)]
        for field in file_fields:
            names = (model._base_manager.exclude(**{field.name: ""})
                     .exclude(**{f"{field.name}__isnull": True})
                     .values_list(field.name, flat=True))
            files.extend((field.storage, name) for name in names if name)
    return files


def _delete_files(files):
    for storage, name in files:
        try:
            storage.delete(name)
        except Exception:
            _log.warning("factory reset: could not delete file %s", name)


def factory_reset(md_user):
    """Wipe everything except md_user's account. Returns deleted counts.

    Raises on failure; the surrounding transaction rolls back so a failed
    reset deletes nothing.
    """
    models = _models_to_wipe()
    files = _collect_files(models)
    deleted = {}
    with transaction.atomic():
        # FK order: deleting a parent cascades to children, but PROTECT
        # relations block until the child rows go first. Loop with a
        # savepoint per model until a full pass deletes nothing more;
        # whatever remains after that is a real error and rolls back.
        pending = list(models)
        while pending:
            progressed = False
            blocked = []
            for model in pending:
                qs = model._base_manager.all()
                if model is type(md_user):
                    qs = qs.exclude(pk=md_user.pk)
                if not qs.exists():
                    progressed = True
                    continue
                try:
                    with transaction.atomic():
                        _total, per_model = qs.delete()
                except (ProtectedError, IntegrityError):
                    blocked.append(model)
                    continue
                progressed = True
                for label, count in per_model.items():
                    if count:
                        deleted[label] = deleted.get(label, 0) + count
            if not blocked:
                break
            if not progressed:
                # Force the error out so the whole reset rolls back.
                model = blocked[0]
                qs = model._base_manager.all()
                if model is type(md_user):
                    qs = qs.exclude(pk=md_user.pk)
                qs.delete()
                break
            pending = blocked
        # First record of the fresh database: who reset it, and when
        # (timestamp is auto_now_add).
        AuditLog = apps.get_model("audit", "AuditLog")
        AuditLog.objects.create(
            user_id=md_user.pk,
            user_name=getattr(md_user, "full_name", "") or "",
            user_role="md", module="api_v1", action="factory_reset",
            object_type="accounts.User", object_id=str(md_user.pk),
            description=("MD wiped the database (factory reset). All "
                         "staff except the MD and all records were "
                         "deleted for fresh recording."))
        if files:
            transaction.on_commit(lambda: _delete_files(files))
    return deleted
