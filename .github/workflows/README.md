# CI/CD lifecycle

Flowgent follows the same PR-to-release lifecycle as AuthGuard. Delivery files
remain in their owning root directories: workflows and helper scripts under
`.github/`, the product chart under `deploy/helm/flowgent/`, the backend image
under `deploy/docker/`; the frontend source stays under `web/` and its image
recipe is `deploy/docker/Dockerfile.web`.

## Pull requests

`.github/workflows/ci.yml` runs for every PR revision targeting `main`:

1. Derive `dirty-pr<PR>-<head-sha-8>` image tags and
   `<chart-base-version>-dirty.pr<PR>.g<head-sha-8>` chart versions.
2. Build amd64 and arm64 images on native runners, then assemble and push
   `ghcr.io/flowgent-labs/flowgent` and `ghcr.io/flowgent-labs/flowgent-web` dirty indexes.
   Both architectures run the sandbox isolation tests; its syscall filters use
   the native Linux ABI.
3. Build the Go binary and run Go, web, runner, Helm, and integration tests.
4. Lint, render, and push `flowgent-charts-<dirty-version>.tgz` to
   `oci://ghcr.io/flowgent-labs/flowgent-charts`; retain the tgz as a workflow artifact.
5. Run the complete security-autonomy-fixer E2E against those exact images and
   upload its reports and screenshots.

Workflow concurrency is scoped to the PR number with `cancel-in-progress: true`:
each new commit cancels all jobs in the previous run for that PR. The two E2E
backends share a queued lock for their external acceptance PR, so they cannot
write to it simultaneously; this lock does not prevent cancellation of the
superseded workflow. Cancelled status-comment jobs do not overwrite newer runs.

The workflow maintains one CI status comment on the PR rather than adding a new
comment for every revision. E2E summary tables are embedded as Markdown, not
wrapped in a text code block. Reports share a bounded comment budget so the
final status and artifact links remain visible.

GitHub-hosted E2E jobs explicitly use `IN_GFW=false` / `IN_CN_GFW=false`:
CI build arguments select the upstream multi-architecture base images because
the local Aliyun mirrors contain single-platform manifests. Dockerfile defaults
retain the CN mirrors. E2E runtime images come from their declared upstream
registries and do not require a developer's jump-host loader. Local CN environments retain their existing
mirror-pull policy. E2E jobs use Ubuntu 24.04 LTS by default, matching the locally
verified Kubernetes environment; `FLOWGENT_E2E_RUNNER` can select another runner.
The disposable k3s cluster disables its default Traefik ingress; the application
uses its isolated Envoy Gateway and does not need a second host-port ingress.
The k3s version is pinned to `v1.35.0+k3s1`, matching AuthGuard CI and the
locally verified default VM, to keep cluster APIs reproducible.
SonarQube Compose startup first starts PostgreSQL, SonarQube
and its credential initializer, generates a real API token, then starts MCP.
The interpolation placeholder is never used to start the MCP service.
Both E2E backends consume the published AuthGuard 6.2.0 runtime and Web images,
matching the locked `authguard-charts` dependency. The Kubernetes job installs
cert-manager from the vendored chart before issuing the E2E certificates. Kubernetes
persistence is owned by the verifier's pgvector StatefulSet; CI does not start a
second, unused PostgreSQL container. Failed storage startup captures pod, PVC,
event and provisioner logs before cleanup.
The E2E Compose override requires Compose 2.24.4 or newer: `!override` replaces
published ports instead of inheriting production bindings. The formal stack's
EMQX dashboard uses port 18084, leaving 18083 for AuthGuard management. PostgreSQL
uses a startup probe so initialization and recovery are not interrupted by its
liveness probe.
The build/test job and both E2E jobs share the Go workspace dependency key (`go.work.sum` and
`pkg/*/go.sum`), so E2E console builds can reuse the validated build cache.
PostgreSQL starts as UID/GID 999 with kubelet-managed volume ownership; custom
images can override `postgresql.podSecurityContext`. Hosted runners use direct
outbound access when no proxy is configured. The same Gateway origin serves native OIDC callbacks, AuthGuard's ESM remote,
management API routes, and the business application.

Complete remediation E2E explicitly selects the official DeepSeek provider and
requires the `DEEPSEEK_API_KEY` Actions Secret. The deterministic provider remains
available for orchestration scenarios; it cannot establish repair of real Sonar
findings. GitHub delivery uses the declared real GitHub MCP and requires
`FLOWGENT_E2E_GITHUB_TOKEN` with write access to the configured acceptance repository.

## Merged PR releases

`.github/workflows/release.yml` runs for every merged PR. Releases queue with
`queue: max` and run serially, so consecutive merges do not replace pending
releases or allocate the same version. See GitHub's
[concurrency rules](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency)
for queue and cancellation semantics. The PR title selects the version bump:

- `refactor:` or `refactor(scope):` — major
- `feat:` or `feat(scope):` — minor
- All other titles, including `fix:`, `docs:`, and `chore:` — patch

Before publishing, CD verifies that the merged tree matches the PR's final head
and that the latest CI run for that exact PR/head completed successfully,
including both E2E backends. A branch that has fallen behind `main` must be
updated and pass CI before merging; a tree mismatch stops promotion.

CD promotes the two tested dirty indexes without building images. A release
index receives distinct version/revision annotations, while all platform
manifest digests remain identical to CI. This separate index lets cleanup delete
the dirty package version without deleting its formal tags. CD pulls the tested
dirty Chart from GHCR and repackages it with only `version` and `appVersion`
changed. Both images and the chart use the same semantic version:

- `ghcr.io/flowgent-labs/flowgent:<version>`
- `ghcr.io/flowgent-labs/flowgent-web:<version>`
- `oci://ghcr.io/flowgent-labs/flowgent-charts --version <version>`

Images also receive `latest`; the chart's default image tags inherit
`appVersion`. The chart name is `flowgent-charts` to match Helm's required OCI
basename; application labels and resource names remain stable.

Only after all artifacts are verified does CD create `v<version>` on the merge
commit and attach the same tgz to a GitHub Release. Reruns reuse that commit's
existing version and verify formal artifacts without requiring already deleted
dirty sources.

Cleanup then deletes all three packages' versions carrying this PR's dirty
prefixes, including revisions removed by force-push. It checks that the PR was
merged and refuses versions shared with formal tags or another PR. Untagged
platform manifests remain because formal indexes reference them. Dirty tags from
other open PRs remain until those PRs release. A cleanup API/permission error
fails the release workflow and is shown separately in the PR status comment;
rerun the failed cleanup job after resolving it.

## GHCR permissions

Images and charts belong to the source repository's organization, `flowgent-labs`.
Workflows authenticate as `github.actor` with the built-in `GITHUB_TOKEN`;
publishing and cleanup jobs declare `packages: write`. No additional registry
PAT or username variable is required. The workflow repository must have admin
access to its three packages for version deletion. Existing packages created
outside Actions must grant that access in their package settings.

See GitHub's [Container registry authentication](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry#authenticating-to-the-container-registry).
Fork PRs without write credentials cannot publish packages with this workflow.
