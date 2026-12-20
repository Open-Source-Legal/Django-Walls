# Releasing

Releases are published to PyPI by `.github/workflows/publish.yml` using
[Trusted Publishing](https://docs.pypi.org/trusted-publishers/). GitHub proves
its identity to PyPI for each run, so no API token is stored anywhere.

## One-time setup

The project does not exist on PyPI yet, so it is registered as a *pending*
publisher. The first successful upload creates it.

### 1. PyPI

Sign in at <https://pypi.org>, open **Your account → Publishing**, and under
**Add a new pending publisher** choose **GitHub** and enter:

| Field | Value |
| --- | --- |
| PyPI Project Name | `django-walls` |
| Owner | `Open-Source-Legal` |
| Repository name | `Django-Walls` |
| Workflow name | `publish.yml` |
| Environment name | `pypi` |

### 2. TestPyPI (optional, for rehearsals)

TestPyPI is a separate site with its own account. At <https://test.pypi.org>,
repeat step 1 with the same values except **Environment name**: `testpypi`.

### 3. GitHub environments (recommended)

In the repository, open **Settings → Environments** and create `pypi` (and
`testpypi` if you did step 2). On `pypi`, add yourself under **Required
reviewers**. A release then waits for your approval before anything is
uploaded. The workflow creates the environments on first use if they are
missing, but without that protection.

## Rehearsing a release

**Actions → Publish → Run workflow** builds the package from the selected
branch, runs the tests and uploads to TestPyPI. Check the result at
<https://test.pypi.org/project/django-walls/> and try it with:

```bash
pip install --index-url https://test.pypi.org/simple/ --extra-index-url https://pypi.org/simple/ django-walls
```

## Making a release

1. Set the version in `walls/__init__.py` (`__version__`). It is the only
   place the version is written.
2. Move the entries under "unreleased" in `CHANGELOG.md` to the new version.
3. Commit and push to `main`. Wait for CI to pass.
4. On GitHub, **Releases → Draft a new release**. Create a tag `v<version>`
   (for example `v0.1.0`) on `main`, write the notes, and publish.

Publishing the release starts the workflow. It refuses to upload if the tag
does not match `__version__`, runs the tests, builds the sdist and wheel,
checks them with `twine`, and uploads to PyPI.

A version can be uploaded to PyPI only once. If a release is wrong, fix it and
release a new version; do not try to replace the files.
