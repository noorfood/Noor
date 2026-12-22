#!/usr/bin/env bash
# Manual migrate gate (Phase 1 approval): build installs + collectstatic only.
# Database migrations are an explicit manual step after verified backup.
# See docs/RUNBOOK_DEPLOY.md. Do NOT add migrate here.
set -o errexit
pip install -r requirements.txt
python manage.py collectstatic --noinput
