#!/bin/bash
set -e
cd "$(dirname "$0")"
command -v python3.12 >/dev/null || { echo "Install Python 3.12 from python.org first"; exit 1; }
[ -f .env ] || printf 'export OFFICER_API_KEY=%s\nexport PII_PEPPER=%s\n' "$(openssl rand -hex 16)" "$(openssl rand -hex 32)" > .env
source .env
cd backend
[ -d .venv ] || python3.12 -m venv .venv
source .venv/bin/activate
pip install -q -r requirements.txt
echo "Starting CivicTriage AI API & Portal..."
uvicorn api_server:app --host 0.0.0.0 --port 8000 &
trap "kill $!" EXIT
streamlit run app.py
