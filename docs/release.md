# Releasing

Releases are tag-driven. A tag creates a PyPI release and a GitHub Release, and
makes that version available to `uvx` and `gh skill install`.

## What a release ships

| Artifact | Where | Installed with |
| --- | --- | --- |
| Python package | PyPI (`surf-pal`) | `uvx surf-pal` |
| Wheel + sdist | GitHub Release assets | `uv tool install`, `pip` |
| Agent skill | The repository itself, at the tag | `gh skill install` |

There is deliberately no separate `.skill` archive: `gh skill` installs the
directory from the repo, tracks the source and can update it.

## One-time setup

1. **PyPI trusted publisher.** On PyPI, add a pending publisher for the project
   `surf-pal` with owner `matheusgalvao1`, repository `surf-pal`, workflow
   `release.yml` and environment `pypi`. No API token is stored in GitHub.
2. **GitHub environment.** Create an environment named `pypi` in the repository
   settings, matching the publisher above. Add reviewers there if you want a
   manual gate.
3. **Tag protection.** `gh skill publish` warns about this: protect `v*` tags with
   a ruleset so a release tag cannot be moved after publishing.
4. **Discovery topic.** The repository needs the `agent-skills` topic for
   `gh skill search` to find it. It is set; keep it.

## Versioning

`pyproject.toml` is the only place a version is written. `surf_pal.__version__`
reads installed package metadata, so it follows automatically. The release
workflow refuses to run when the tag and `pyproject.toml` disagree.

Patch for fixes, minor for new tools or fields, major for breaking response
changes. Once a version is on PyPI it cannot be replaced, only yanked.

## Cut a release

```sh
# 1. Bump the version
$EDITOR pyproject.toml

# 2. Refresh the lock and verify
uv sync
uv run pytest -q
uvx ruff check .
uvx ruff format --check .

# 3. Validate the skill and the build
gh skill publish --dry-run
uv build

# 4. Commit, tag, push
git commit -am "Release 0.2.0"
git tag v0.2.0
git push origin main
git push origin v0.2.0
```

The tag starts `.github/workflows/release.yml`:

1. checks `vX.Y.Z` matches `pyproject.toml`,
2. builds the wheel and sdist,
3. publishes to PyPI with OIDC (no token),
4. creates the GitHub Release with generated notes and both artifacts.

## Verify

```sh
uvx surf-pal@0.2.0                      # starts the MCP server; Ctrl-C to stop
uv tool install surf-pal==0.2.0         # optional, installs the command
gh skill install matheusgalvao1/surf-pal surf-pal@v0.2.0 --scope user --agent claude-code
```

Then point a client at `uvx surf-pal@0.2.0` and ask a question. A release is not
done until the install path works from a clean machine.

## When something goes wrong

- **Before the PyPI upload**: delete the tag (`git tag -d`, `git push --delete`),
  fix, and tag again. Nothing was published.
- **After the PyPI upload**: the version is spent. Bump to the next patch and
  release that; yank the bad version on PyPI if it is dangerous, but do not try to
  reuse the number.
- **Skill-only fix**: skill content is versioned by the repo and the tag. A fix
  still needs a new tag for `gh skill install @version` to see it; users on the
  default branch get it immediately.

## The skill's install metadata

`gh skill install` rewrites the installed copy's frontmatter with source-tracking
keys (`metadata.github-*`, or `local-path` for `--from-local`). Those keys belong
to the installed copy, never to this repository. If you copy an installed skill
back, strip them with:

```sh
gh skill publish --fix
```

`tests/test_skill.py` parses the frontmatter with a real YAML parser, which is how
an unquoted `key: value` in the description was caught before release.
