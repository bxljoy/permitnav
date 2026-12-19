# A temporary PermitNav build of Caddy, NOT an official Caddy image: the official 2.11.9 with
# security fixes that no Caddy release has yet. Why, how it was checked, and when it goes:
# README.md beside this file.
#
# Built as Caddy's own release is (.goreleaser.yml: a module "caddy" with the standard
# modules, the same flags and tags), but for the versions, and without the stamp of Caddy's
# git commit, which a build outside its checkout cannot have.

FROM --platform=linux/amd64 golang:1.27.5-alpine3.24@sha256:73ccbb50bd7aee45389a12248d61e76f144a841429551fd6208201b535b09868 AS build
WORKDIR /src
ENV GOTOOLCHAIN=local GOOS=linux GOARCH=amd64 GOAMD64=v1 CGO_ENABLED=0
COPY go.mod go.sum main.go ./
# Every module against the hashes in go.sum
RUN go mod download && go mod verify
RUN go build -mod=readonly -buildvcs=false -trimpath -ldflags '-s -w' \
      -tags nobadger,nomysql,nopgx -o /out/caddy .
# The licences and notices of everything linked in: each linked package's folder and those
# above it, up to its module. A module without one stops the build.
RUN set -eu; \
    go list -deps -tags nobadger,nomysql,nopgx \
      -f '{{with .Module}}{{if not .Main}}{{.Path}} {{.Dir}} {{$.Dir}}{{end}}{{end}}' . > /tmp/packages; \
    while read -r module root dir; do \
      while :; do \
        to="/out/licenses/$module${dir#"$root"}"; \
        find "$dir" -maxdepth 1 -type f \( -iname 'licen[cs]e*' -o -iname 'copying*' \
          -o -iname 'notice*' -o -iname 'authors*' -o -iname 'patents*' \) \
          -exec mkdir -p "$to" \; -exec cp {} "$to/" \; ; \
        [ "$dir" != "$root" ] || break; \
        dir=${dir%/*}; \
      done; \
      [ -n "$(find "/out/licenses/$module" -maxdepth 1 -type f 2>/dev/null)" ] \
        || { echo "no licence file in $module" >&2; exit 1; }; \
    done < /tmp/packages; \
    mkdir -p /out/licenses/go && cp /usr/local/go/LICENSE /out/licenses/go/

# The capability the official image gives the program (set here, so that the final image
# holds the program once)
FROM --platform=linux/amd64 caddy:2.11.9@sha256:ba5419d52b77fc3e52d78418342ed27f009d9d36dbae790d12a5dfbbde1b4ab7 AS program
COPY --from=build /out/caddy /usr/bin/caddy
RUN setcap cap_net_bind_service=+p /usr/bin/caddy && caddy version

# Everything else is the official image: its command, user, folders, volumes and defaults.
FROM --platform=linux/amd64 caddy:2.11.9@sha256:ba5419d52b77fc3e52d78418342ed27f009d9d36dbae790d12a5dfbbde1b4ab7
# Only the packages with a High finding that has a fix. Caddy uses neither: they are the
# image's shell tools and curl's OpenSSL. At least these versions, or the build fails.
RUN apk upgrade --no-cache libcrypto3 libssl3 busybox busybox-binsh ssl_client \
 && apk info -e 'libcrypto3>=3.5.10-r0' 'libssl3>=3.5.10-r0' 'busybox>=1.37.0-r35' \
      'busybox-binsh>=1.37.0-r35' 'ssl_client>=1.37.0-r35' | wc -l | grep -qx 5
COPY --from=program /usr/bin/caddy /usr/bin/caddy
COPY --from=build /out/licenses /usr/share/licenses/caddy
COPY README.md /usr/share/doc/permitnav-caddy/README.md
LABEL org.opencontainers.image.title="permitnav-caddy (temporary, unofficial)" \
      org.opencontainers.image.description="Caddy 2.11.9 rebuilt by PermitNav with security fixes not yet in a Caddy release. Not an official Caddy image; for PermitNav's own use until there is one." \
      org.opencontainers.image.version="v2.11.9-permitnav.1" \
      org.opencontainers.image.vendor="PermitNav (not affiliated with the Caddy project)" \
      org.opencontainers.image.url="https://github.com/bxljoy/permitnav/tree/main/deploy/caddy" \
      org.opencontainers.image.documentation="https://github.com/bxljoy/permitnav/blob/main/deploy/caddy/README.md" \
      org.opencontainers.image.source="https://github.com/bxljoy/permitnav" \
      org.opencontainers.image.base.name="docker.io/library/caddy:2.11.9" \
      org.opencontainers.image.base.digest="sha256:ba5419d52b77fc3e52d78418342ed27f009d9d36dbae790d12a5dfbbde1b4ab7"
