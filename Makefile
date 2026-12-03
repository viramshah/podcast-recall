.PHONY: test lint app

# Tests are plain unittest classes, so `python -m unittest discover -s tests -t .` also works.
test:
	uv run pytest -q

lint:
	uv run ruff check .

# The R1 tester app: dist/Podcast Recall.app and dist/PodcastRecall-<version>.dmg.
# Secrets: see packaging/README.md.
app:
	bash packaging/build_app.sh
