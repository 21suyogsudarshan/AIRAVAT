#!/bin/bash
set -e
cd "$(dirname "$0")"
IP=$(ipconfig getifaddr en0 || ipconfig getifaddr en1) || { echo "Connect your Mac to Wi-Fi first"; exit 1; }
echo "http://$IP:8000" > mobile-app/api_url.txt
git add -A
git commit --allow-empty -m "Build APK"
git push -u origin HEAD
echo "Build started. Open your repository on github.com, then the Actions tab."
