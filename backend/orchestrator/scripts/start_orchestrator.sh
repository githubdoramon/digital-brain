#!/bin/sh
set -eu

python scripts/graph_release_admin.py startup
exec uvicorn app:api --host 0.0.0.0 --port 8000
