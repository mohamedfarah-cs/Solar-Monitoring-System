#!/usr/bin/env bash
#
# Create the Python environment and install the requirements.
# Run it from the top folder of the repository.
#
# Author: Bard Physics Lab

set -euo pipefail

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
mkdir -p data

echo "Pi setup complete."
echo "Next steps:"
echo "  1. Edit raspi/config/app_config.example.json or point BARDBOX_APP_CONFIG at a real config."
echo "  2. Run: uvicorn raspi.main:app --host 0.0.0.0 --port 8000 --app-dir ."
echo "  3. Create a systemd service once the deployment is ready."

