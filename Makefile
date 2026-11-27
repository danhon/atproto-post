# The two commands that matter, spelled once each so a release cannot be cut
# without the checks. `make tag` exists because the failure it prevents is a
# human typing `git tag` after remembering to run the tests — which is the
# shape of atproto-post#1: v0.4.0 bumped the version without the lockfile, so
# the tag's own CI run failed and points at a red commit for good.
.PHONY: test release-check tag

test:
	uv run pytest -q

# Everything a tag needs to be true, and the reason each one is here:
#   `uv lock --check`   the lockfile describes pyproject (atproto-post#1)
#   `uv sync --locked`  CI's install, so the check is the one CI runs
#   the tests           a tag is a release, not just a commit
#   a clean tree        so the tag names code that exists in git
release-check:
	uv lock --check
	uv sync --locked -q
	uv run pytest -q
	@git diff --quiet || { \
		echo "release-check: the working tree is dirty; commit it before tagging" >&2; \
		exit 1; }
	@echo "release-check: lock, tests and tree are clean"

# `make tag VERSION=0.5.0`: bump, lock, check, commit, tag. Prints the push.
tag:
	@test -n "$(VERSION)" || { echo "usage: make tag VERSION=0.5.0" >&2; exit 1; }
	@test -z "$$(git status --porcelain)" || { \
		echo "make tag: commit or stash first, so the tag is a single change" >&2; exit 1; }
	sed -i 's/^version = ".*"$$/version = "$(VERSION)"/' pyproject.toml
	uv lock
	@test "$$(sed -n 's/^version = "\(.*\)"$$/\1/p' pyproject.toml)" = "$(VERSION)" || { \
		echo "make tag: pyproject's version is not $(VERSION); uv lock may have rewritten it" >&2; exit 1; }
	$(MAKE) --no-print-directory release-check
	git add pyproject.toml uv.lock
	git commit -m "v$(VERSION)"
	git tag -a "v$(VERSION)" -m "v$(VERSION)"
	@echo "tagged v$(VERSION): push with \`git push origin main v$(VERSION)\`"
