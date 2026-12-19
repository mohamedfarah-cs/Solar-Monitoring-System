#!/usr/bin/env bash
#
# Restart the bardbox-monitor service and show its status.
#
# Author: Bard Physics Lab

set -euo pipefail

sudo systemctl restart bardbox-monitor
sudo systemctl status bardbox-monitor --no-pager

