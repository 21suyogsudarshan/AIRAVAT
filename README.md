# CivicTriage AI
Single intake channel (CITIZEN_APP). AI only recommends; officers confirm or override. Nothing closes tickets.

## Backend (Python 3.12), terminal 1
    cd backend
    python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
    pip install -r requirements.txt
    export OFFICER_API_KEY="$(openssl rand -hex 16)"; echo $OFFICER_API_KEY
    export PII_PEPPER="choose-a-long-secret-and-keep-it"
    export GEMINI_API_KEY="your-key"        # optional; keyword fallback without it
    # export GEMINI_MODEL="gemini-3.5-flash"   # default: gemini-3.5-flash-lite
    uvicorn api_server:app --host 0.0.0.0 --port 8000

## Website, terminal 2
    cd backend && source .venv/bin/activate
    streamlit run app.py          # http://localhost:8501, paste the officer key in the sidebar

## Test
    cd backend && python test_e2e.py

## Android .apk (needs Node 20+ and a free Expo account)
Edit `mobile-app/eas.json` and set EXPO_PUBLIC_API_URL to your computer's LAN IP or an HTTPS URL.

    cd mobile-app
    npm install && npx expo install --fix
    npm install -g eas-cli && eas login
    eas build:configure -p android
    eas build -p android --profile preview    # prints the .apk download link

## Before real public use
- Serve over HTTPS and remove `usesCleartextTraffic` from app.json.
- Add rate limiting and OTP verification; replace the shared officer key with per-officer logins
  (officer_id is currently self-declared).
- Publish the ledger head hash externally: a chain alone cannot detect a full rewrite or removed tail.
- Complaint text goes to Google when Gemini is enabled; only 10-digit phone patterns are redacted.
