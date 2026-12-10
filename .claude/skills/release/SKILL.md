---
name: release
description: Cut an Afterglow release, from picking the version number and drafting the release notes from what changed since the last tag, to tagging main, publishing the GitHub Release, and checking that the Docker image was published as X.Y.Z and X.Y. Use whenever the task is a release or its notes, such as "let's do a release", "tag 1.2", "cut a patch release", "write release notes", "what's changed since the last release", or "is the new version published".
---

# Releasing Afterglow

A release is a `vX.Y.Z` tag on `main` plus a GitHub Release with notes. Pushing the tag runs
`.github/workflows/docker.yml`, which runs the tests and publishes `ghcr.io/htristan/noma-afterglow:X.Y.Z` and `:X.Y`
for amd64 and arm64. `:latest` isn't tied to releases: every push to `main` moves it, so between releases it runs
ahead of the newest version tag.

Tags and releases are public, and a tag publishes an image the moment it's pushed. **Show the user the version and
the draft notes, and wait for their go-ahead, before creating the tag.**

## 1. See where things stand

```sh
git fetch origin --tags
git describe --tags --abbrev=0 origin/main          # the last release
git log --oneline <last-tag>..origin/main           # anything to release?
gh run list --workflow docker.yml --branch main --limit 1 --json headSha,conclusion
```

Release the commit at the tip of `origin/main`, and only if its `main` build passed: that build is the image the
tag will be. If the build failed, fix it on `main` first.

## 2. Pick the version

- **Patch** (1.1.0 → 1.1.1): fixes only.
- **Minor** (1.1 → 1.2): new features, or any change an existing user doesn't have to act on.
- **Major** (1 → 2): an upgrade that breaks without the user doing something, such as a required setting that's
  new or renamed, a `compose.yaml` change the old file can't run with, data that doesn't carry over, or an API
  endpoint removed.

The tag must have three parts: `v1.2.0`, not `v1.2`. The workflow only reads full versions, and `v1.2` would publish
nothing but a `sha-` tag. For a test build, a pre-release such as `v1.2.0-rc.1` publishes only `:1.2.0-rc.1` and
leaves `:1.2` alone. Mark its GitHub Release with `--prerelease`.

## 3. Gather what changed

```sh
git log --no-merges --format='--- %h %s%n%b' <last-tag>..origin/main
git diff --stat <last-tag> origin/main
git diff <last-tag> origin/main -- README.md .env.example compose.yaml docs/API.md
```

The commit bodies explain why each change was made, and the README and `.env.example` diffs have the wording users
already see. Look closely at the following, because each one needs a line under "Upgrading":
- `compose.yaml` or `.env.example`: new, renamed or no-longer-required settings. A user's old `compose.yaml` passes
  only the variables it lists, so a new setting needs the new file.
- `docs/API.md` and `noma/web.py`: changed endpoints or status codes.
- `noma/store.py`: changes to how `data/` is saved. Confirm old settings still load.

## 4. Write the notes

The reader runs Afterglow at home and wants to know what's new, what's fixed, and whether to do anything when they
upgrade. Write it in their words: name a setting or a page (Setup › Hub) only if they'd see it. Leave out tests, CI,
refactors and internals, unless they change what a user sees.

Title: `Afterglow X.Y` (`Afterglow X.Y.Z` for a patch). Body:

````markdown
## What's new

**<What they can do now, as a sentence.>** <A sentence or two on how it works or where to find it, with a link
to the README or docs/API.md when the setup is there.>

## Fixes

- **<What no longer goes wrong, from the user's side.>** <What it does now.>

## Upgrading

```sh
docker compose pull && docker compose up -d
```

Your strings, zones, looks and schedules carry over.

- <Each thing a user should do or know: settings to add, keep or drop, when to download the new compose.yaml or
  .env.example, API changes.>
````

Leave out a section that has nothing in it, but keep "Upgrading" even when all it holds is the pull command. Link to
files on GitHub with full URLs (`https://github.com/htristan/noma-afterglow/blob/main/...`), since the notes are read
on the release page. [v1.1.0](https://github.com/htristan/noma-afterglow/releases/tag/v1.1.0) is a good example.

Write the draft to a file in the scratchpad for `--notes-file`, and show it to the user.

## 5. Check before publishing

The repo is public. Make sure the notes contain no IP addresses, MAC addresses, hostnames, domains or names. If
`CLAUDE.local.md` exists, nothing from it may appear. Describe Afterglow as independent and unofficial, never as
connected to NOMA. Then wait for the user's go-ahead.

## 6. Tag and publish

```sh
git tag -a vX.Y.Z <sha> -m "Afterglow X.Y.Z"
git push origin vX.Y.Z
gh release create vX.Y.Z --title "Afterglow X.Y" --notes-file <notes.md> --verify-tag
```

Tag the exact commit you checked in step 1 (its sha), not whatever `main` is by then.

## 7. Check the image was published

Find the tag's run (`gh run list --workflow docker.yml --event push --branch vX.Y.Z`), then wait for it in the
background with `gh run watch <id> --exit-status`. Don't poll. Once it passes, check the registry without logging
in, the way a user would. The `gh` token can't read packages.

```sh
tok=$(curl -s "https://ghcr.io/token?scope=repository:htristan/noma-afterglow:pull" | python3 -c "import json,sys; print(json.load(sys.stdin)['token'])")
curl -s -H "Authorization: Bearer $tok" https://ghcr.io/v2/htristan/noma-afterglow/tags/list
for t in X.Y.Z X.Y latest; do printf '%-8s' $t; curl -sI -H "Authorization: Bearer $tok" -H "Accept: application/vnd.oci.image.index.v1+json" https://ghcr.io/v2/htristan/noma-afterglow/manifests/$t | grep -i docker-content-digest; done
```

`X.Y.Z`, `X.Y` and `latest` should show the same digest, and the previous version's tags should be unchanged.

## If something goes wrong

- **The tag's build fails:** fix it on `main` and release the next patch version. Don't move or reuse a tag that's
  been pushed, because someone may already have pulled it.
- **The notes need a correction:** `gh release edit vX.Y.Z --notes-file <notes.md>`. This changes only the page.
- **A release has to be withdrawn:** that's the user's call. Deleting the release, the tag or an image can't be
  undone, so ask before doing any of them.
