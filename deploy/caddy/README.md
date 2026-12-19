# A temporary Caddy image

**This is not an official Caddy image.** It is Caddy 2.11.9, unmodified, built again by
PermitNav with security fixes in Go and in two libraries that no Caddy release has yet. It is
for PermitNav's own use, without support, and goes as soon as there is an official release
with the fixes. Caddy is a project of its own (<https://caddyserver.com>), under the Apache
License 2.0; PermitNav is not affiliated with it.

Published as `ghcr.io/bxljoy/permitnav-caddy`, for linux/amd64 only. Production runs it only
if `deploy/compose.prod.yml` names it, by digest.

## What differs from the official image

The base is the official `caddy:2.11.9`, by digest. Its command, user, folders, volumes and
file permissions stay. The program belongs to root here, not to the release job's user.

| Changed | From | To | Why |
| --- | --- | --- | --- |
| Go | 1.27.3 | 1.27.5 | CVE-2026-97044, -97047, -97048, -97049, -97050, -97053, -97054 |
| `golang.org/x/net` | 0.60.0 | 0.64.0 | Its own copy of the code of CVE-2026-97044 and -97047, which a newer Go does not change; CVE-2026-78661, -97045 |
| `klauspost/compress` | 1.20.1 | 1.20.2 | CVE-2026-116591, a patch release |
| `golang.org/x/crypto`, `sys`, `term`, `text` | | 0.60.0, 0.50.0, 0.48.0, 0.44.0 | The least that `x/net` 0.64.0 accepts |
| `golang.org/x/sync` | 0.23.0 | 0.25.0 | The least that `x/text` 0.44.0 accepts |
| Alpine `libcrypto3`, `libssl3` | 3.5.9-r0 | 3.5.10-r0 or newer | CVE-2026-107494, -124709 (used by `curl` in the image, not by Caddy) |
| Alpine `busybox`, `busybox-binsh`, `ssl_client` | 1.37.0-r31 | 1.37.0-r35 or newer | CVE-2026-38754, -124747, -140044 (the shell tools, not Caddy) |

Left alone on purpose: findings without a fix (`go-jose`), and those in parts that the
Caddyfile does not use (OpenTelemetry tracing, Alpine's `zlib`).

## How it is built

As Caddy's release is: a module `caddy` with the standard modules (`main.go` is Caddy's own
file), and the flags and tags of its `.goreleaser.yml`. Our program lacks one thing by intent:
the stamp of Caddy's git commit, which Go writes only inside Caddy's own checkout.

To see that these are the official steps, the official program was built again from them, on
2026-12-19, **byte for byte** (SHA-256
`a563843e11cbce39c557bd429ebb787d56f49d51d9bbb3292cd9b36b37a60cdf`, `/usr/bin/caddy` in the
official linux/amd64 image). To repeat it: clone Caddy at `v2.11.9` (commit `0d98cae`); in a
folder `caddy-build` inside it, put `cmd/caddy/main.go`, `go mod init caddy` with Go 1.27.3,
require Caddy v2.11.9 and `go mod tidy`; then, with the Dockerfile's variables and
`GOTOOLCHAIN=go1.27.3`, run its `go build` without `-buildvcs=false`. One line matters more
than it seems: `go` in `go.mod` also chooses Go's runtime defaults, so it names the Go version
that builds, as in the official build.

- Base images are named by digest, and every Go module is checked against `go.sum`.
- Alpine's packages are checked by Alpine's signature and a least version. Alpine removes old
  versions, so an exact one would soon stop the build. The image's digest fixes what is in it.
- The licences and notices of everything linked in are in `/usr/share/licenses/caddy`.

The `Caddy image` workflow builds it. On a pull request, nothing is published and the job can
only read. On `main` it publishes, then pulls the image back by digest and checks that one
(`scripts/ci/verify-caddy-image.sh`); only then does the tag `current` move to it. Checked are: versions and modules, `govulncheck` and Trivy, and the
production Caddyfile in this image and the official one side by side, with test certificates.

## Putting it in production

A change of its own, with the owner's approval:

1. Run `scripts/ci/check-caddy-release.sh`. If there is a newer official release, use that.
2. Once only, best right after the first publication: GitHub makes a new package private.
   Make `permitnav-caddy` public in its settings, and see that it can be pulled without an account, as the VM does:
   `DOCKER_CONFIG=$(mktemp -d) docker pull --platform linux/amd64 ghcr.io/bxljoy/permitnav-caddy@sha256:<digest>`.
3. Write down the image that runs now:
   `sudo docker inspect -f '{{.Image}} {{.Config.Image}}' permitnav-caddy-1` and
   `sudo docker image inspect -f '{{.RepoDigests}}' <the image>`.
4. In `deploy/compose.prod.yml`, name the digest from a `Check the published image` job that
   passed. Merge; the VM deploys it within about five minutes of the checks. Certificates and
   logs are in volumes and stay. Caddy itself is away for around a second, but the API starts
   anew too, as after every merge, and the site answers 502 until it has loaded its model.
5. When the `permitnav-deploy` log says `deployed`, from another computer:
   `bash deploy/caddy/check-site.sh <domain>`. A 502 before that is the API starting; no
   connection, or a wrong certificate, is Caddy. The deploy itself asks for a page over HTTPS
   and rolls back if none comes, but it does not look at headers, redirects or logs.

### Rolling back

- **Normally:** revert that change. It takes CI and the next five-minute check.
- **At once, if the site is down:** on the VM, in `/opt/permitnav`, with the digest from step 3:

  ```
  printf 'services:\n  caddy:\n    image: caddy@sha256:<digest>\n' | sudo tee /root/caddy-rollback.yml
  sudo docker compose -f docker-compose.yml -f deploy/compose.prod.yml \
    -f /root/caddy-rollback.yml up -d --no-deps caddy
  ```

  Then run `check-site.sh` again and revert the change on `main` too: the next deploy or a
  restart of the VM goes back to what `main` says. Remove the file afterwards.

## Going back to the official image

The daily `Security review` run warns when Caddy has a newer release, and the workflow then
refuses to publish this image again. The official image can return when it has everything this
one was built for. `docker run --rm caddy:<version> sh -c 'caddy build-info; apk info -v'`
must show at least: Go 1.27.5, `golang.org/x/net` 0.64.0, `klauspost/compress` 1.20.2, and the
Alpine packages in the table above. If only Alpine's are missing, weigh that: Caddy does not
use them. Then:

1. Compare it with this image as above, and name it in `deploy/compose.prod.yml` by digest.
2. Once it runs, remove this folder, the `Caddy image` workflow, the `caddy` job in
   `security.yml`, the `*caddy*` scripts and their tests, and make the package private.

Until then nobody else watches this build. The daily scan shows new findings in the image that
`deploy/compose.prod.yml` names (in `current`, while it names none), and a fix takes a change
here.
