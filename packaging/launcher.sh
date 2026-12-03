#!/bin/bash
# The executable of Podcast Recall.app (Contents/MacOS/PodcastRecall).
# Runs the bundled Python in isolated mode (-I: no PYTHONPATH, no user site, no current folder)
# without writing .pyc files into the signed app (-B). See podcast_recall/desktop.py.
set -euo pipefail
RES="$(cd "$(dirname "$0")/../Resources" && pwd)"
export PODCAST_RECALL_APP=1
export PODCAST_RECALL_BUNDLE_DIR="$RES"
export PATH="$RES/bin:/usr/bin:/bin:/usr/sbin:/sbin"
exec "$RES/python/bin/python3" -I -B -m podcast_recall.desktop "$@"
