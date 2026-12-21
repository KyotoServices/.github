# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

This is the `KyotoServices` organization repository: the public org profile, plus the shared CI, release and deploy workflows that every Kyoto repo calls. [RELEASING.md](RELEASING.md) is the full release and deploy reference.

**This repository is public.** Never commit IP addresses, server UUIDs, panel identifiers, inventories or credentials, including in workflow defaults, tests and documentation. Those live in the private `tools` repo and on the runner.

## Commands

```bash
python -B -m unittest discover -s deploy            # all deploy script tests (offline)
python -B -m unittest discover -s deploy -p test_plugin_release.py   # one file
KYOTO_VERSION=0.0.0 GITHUB_OUTPUT=/dev/stdout bash /path/to/gen-notes.sh   # preview notes; run it in a scratch clone, it rewrites CHANGELOG.md
```

## Architecture

- `.github/workflows/` holds reusable workflows only (`workflow_call`), in families: `gradle-{ci,release}` for plugins and JVM services, `angular-{ci,release}`, `node-lib-{ci,release}` for Web-Shared, `static-release` for the store, and `deploy-{pelican,service,web}`. Each project repo carries thin `ci.yml`, `release.yml` and deploy callers, so a change here takes effect in every caller at once. Keep inputs backward compatible.
- `actions/changelog` builds release notes by sorting commit subjects on their leading verb (Add, Fix, Update, Remove, Bump). A new verb needs adding to the lists in `gen-notes.sh`.
- `deploy/` holds the scripts a self-hosted runner executes when a release is published: `deploy_artifact.py` (plugins), `deploy_service.py` (systemd services) and `deploy_web.py` (sites), over `plugin_files.py` (jar staging and rollback) and `kyoto_deploy.py` (tree staging and recovery). This `kyoto_deploy.py` is a different file from the shared library of the same name in the private `tools` repo, which `load_library()` loads from the runner's `private/` directory.

Release flow: pushing a `v*` tag builds a **draft** release; publishing the draft triggers the deploy. Publishing is the deploy gate, so leave it to a person. RELEASING.md lists what must be in place before CD can be used.

## Gotchas

- Repos that build against a sibling checkout (the web apps, CheatBreaker) need the `SIBLING_TOKEN` secret. When it expires, their CI fails at checkout.
- `profile/README.md` is what github.com/KyotoServices shows.
