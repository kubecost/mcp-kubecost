# Releasing and backporting

Releases are cut by the **release pipeline** workflow (`.github/workflows/release.yml`, manual dispatch).

| Dispatched from | Allowed bump | What it does |
|---|---|---|
| `main` | patch / minor / major | Bumps from the newest tag, publishes the image as `vX.Y.Z` **and** `latest`, marks the GitHub Release as Latest, opens the subchart bump PR on `kubecost/kubecost` `develop`. |
| `release/X.Y` | **patch only** | Bumps from the newest `vX.Y.*` tag, publishes `vX.Y.Z` only (no `latest`), GitHub Release is **not** marked Latest and its notes start at the previous tag of that line. No parent chart PR unless `parent-branch` is set. |
| any branch, `dry-run=true` | n/a | Builds and tests without tagging, pushing or publishing. |

`workflow_dispatch` runs the workflow file **from the branch you dispatch on**, so a `release/X.Y` branch must carry the current `release.yml` and `ci.yml` (see below).

## Verifying a released image

The release pipeline signs a build provenance attestation for each image it publishes. To check an image, with the [GitHub CLI](https://cli.github.com/) signed in:

```bash
gh attestation verify oci://icr.io/kubecost/mcp-kubecost:vX.Y.Z \
  --repo kubecost/mcp-kubecost \
  --signer-workflow kubecost/mcp-kubecost/.github/workflows/release.yml
```

A successful check shows that a run of `release.yml` in this repository attested the image with that digest. A failed one exits non-zero. The provenance records the commit the pipeline was dispatched on, not the version-bump commit that the release tag points to.

- The attestation covers the multi-arch index digest, which is what a `vX.Y.Z` tag resolves to. The single-platform manifests under it have no signed attestation of their own.
- The public ECR copy (`oci://public.ecr.aws/kubecost/mcp-kubecost:vX.Y.Z`) has the same digest, so the same command verifies it.
- Releases published before attestation was added, patches from a `release/X.Y` branch whose `release.yml` predates it, and the `pr-<n>`, branch and `sha-` images from **Docker build**, have no attestation.

## Labels: which lines does a change ship in?

Every PR into `main` needs one of:

- one or more **`vX.Y`** labels: the release lines the change ships in. The line `main` is on (e.g. `v0.18`) means "ships from main". An older line (e.g. `v0.17`) additionally backports to `release/0.17`.
- **`ci-only`**: nothing shipped changes (workflows, docs, tests).

The `require version label` check enforces this (Dependabot is exempt). It only blocks merging once `require-version-label` is a required status check on `main` in the repository ruleset.

## Backporting a merged change

1. Make sure `release/X.Y` exists (first time only, see below) and a `vX.Y` label exists.
2. Add the `vX.Y` label to the merged PR (or before merging). The **backport** workflow cherry-picks the PR onto `release/X.Y` and opens `[Backport release/X.Y] <title>`. Adding labels for several lines opens one PR per line. A label for a line with no `release/X.Y` branch gets an explanatory comment instead.
3. Review and merge the backport PR as usual (CI runs on it).
4. On a conflict no PR is opened; the bot comments the exact commands on the original PR. Resolve by hand:
   ```bash
   git switch -c backport-<n>-to-release-X.Y origin/release/X.Y
   git cherry-pick -x <sha>        # resolve, then git cherry-pick --continue
   ```
5. Add the version's entry to `CHANGELOG.md` on `release/X.Y`, then dispatch the release pipeline from `release/X.Y` with `bump-level=patch` (run once with `dry-run=true` first).
6. Forward-port the changelog section to `main` in a PR (`ci-only` if that is all it changes).

## Starting a maintained line

Only cut `release/X.Y` when the line will actually receive patches. Once it exists, `vX.Y` labels start producing backports.

```bash
git fetch --tags origin
git switch -c release/X.Y vX.Y.Z               # the last release of that line
git checkout main -- .github/workflows/release.yml .github/workflows/ci.yml \
  .github/workflows/integrations-ci-cd-kicker.yaml
git commit -m "ci: carry release workflow onto release/X.Y"
git push -u origin release/X.Y
gh label create vX.Y --description "Also ship on the X.Y line (backport to release/X.Y)" --color 0e8a16
```

`release.yml` calls `ci.yml` and `integrations-ci-cd-kicker.yaml` as reusable workflows, so all three files must exist on the branch; the v0.17.x tags predate their `workflow_call` triggers. `sbom.yml` is not part of the release pipeline and need not be carried over.

Also confirm the ruleset allows the release bot / `DEPLOY_KEY` to push to `release/*` (the version bump commit is pushed to the dispatched branch).

## Pitfalls

- Releases are immutable once published, so every asset (including the SBOMs) must be passed to the single `gh release create` in `build`. Uploading to a published release fails with `HTTP 422: Cannot upload assets to an immutable release`; `build` therefore runs the two Trivy SBOM scans itself, after the version-bump commit (so the root package carries the released version) and before `gh release create`, writing into `dist/`. An existing release cannot be repaired after the fact.
- If the **attest-image** job fails, the GitHub Release exists and the image is already in ICR (including `latest` from `main`), but the Helm index, parent chart, public ECR, Harbor and downstream notification are all skipped. Use **Re-run failed jobs**: it signs the digest already pushed, without rebuilding, then runs the skipped jobs. **Re-run all jobs** fails at the **Bump version** step: it checks out the dispatched commit again, and its push is rejected because the branch already has the bump commit. If the fault is in the workflow itself, a re-run uses the same file, so fix it and release the next patch.
- Never dispatch a minor/major from `release/*`; the pipeline refuses.
- Behaviour that is breaking on `main` (such as `image.registry` precedence) is still breaking when backported: say so in the patch's changelog entry.
- Backports are opt-in per PR. Nothing is backported automatically.
