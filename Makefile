# The commands that matter, spelled once each so a release cannot be cut
# without the checks. `make tag` exists because the failure it prevents is a
# human typing `git tag` after remembering to run the tests — which is the
# shape of atproto-post#1: v0.4.0 bumped the version without the lockfile, so
# the tag's own CI run failed and points at a red commit for good.
.PHONY: test check-tree check-lock-tests release-check tag

test:
	uv run pytest -q

# The tag names code that exists in git. Apart from `tag`, which makes the
# change it is about to commit, nothing should be released from a dirty tree.
check-tree:
	@git diff --quiet || { \
		echo "check: the working tree is dirty; commit it before tagging" >&2; \
		exit 1; }

# The checks themselves. Each is here for a reason:
#   `uv lock --check`   the lockfile describes pyproject (atproto-post#1)
#   `uv sync --locked`  CI's install, so this is the check CI runs
#   the tests           a tag is a release, not just a commit
check-lock-tests:
	uv lock --check
	uv sync --locked -q
	uv run pytest -q
	@echo "check: lock and tests are clean"

# Before a hand-typed `git tag`: the checks, and a reason to start from a
# committed tree. `make tag` runs the same checks after making its change.
release-check: check-tree check-lock-tests

# `make tag VERSION=0.5.0`: bump, lock, check, commit, tag. Prints the push.
tag:
	@test -n "$(VERSION)" || { echo "usage: make tag VERSION=0.5.0" >&2; exit 1; }
	@test -z "$$(git status --porcelain)" || { \
		echo "make tag: commit or stash first, so the tag is a single change" >&2; exit 1; }
	sed -i 's/^version = ".*"$$/version = "$(VERSION)"/' pyproject.toml
	uv lock
	@test "$$(sed -n 's/^version = "\(.*\)"$$/\1/p' pyproject.toml)" = "$(VERSION)" || { \
		echo "make tag: pyproject's version is not $(VERSION); uv lock may have rewritten it" >&2; exit 1; }
	@# The bump is the change being released, so only the lock-and-tests half
	@# applies here; `check-tree` would refuse the commit this recipe is making.
	$(MAKE) --no-print-directory check-lock-tests
	git add pyproject.toml uv.lock
	@# DEV-6: every commit names its host.
	git commit -m "v$(VERSION)" -m "Host: $$(hostname -s)"
	git tag -a "v$(VERSION)" -m "v$(VERSION)"
	@echo "tagged v$(VERSION): push with \`git push origin main v$(VERSION)\`"
