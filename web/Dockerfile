# ---------------------------------------------------------------------------
# Tracelet edge image: the built SPA, served by Caddy.
#
# The frontend and the reverse proxy live in one image on purpose. Caddy serves
# the static build, so there is nothing to synchronise between an image and a
# volume, and no Node runtime in production (F14.AC4, ADR-0003).
#
# Build context is the REPOSITORY ROOT, because the Caddyfile lives there:
#     build: { context: ., dockerfile: web/Dockerfile }
# ---------------------------------------------------------------------------

FROM node:24-alpine AS build

WORKDIR /build

# Local TLS-inspection roots (api/certs/README.md), for npm only. Empty in CI and in
# production, so the fallback is the image's own bundle; on a development machine
# whose antivirus re-signs HTTPS, npm cannot reach the registry without it. Scoped to
# the install step: nothing that runs later inherits the extra trust. A release build
# (ADR-0026) has no root in api/certs/ and passes it as the BuildKit secret `local_ca`
# instead, which is never written to a layer. This stage never ships either way.
COPY api/certs/ /tmp/local-ca/
RUN if ls /tmp/local-ca/*.crt >/dev/null 2>&1; \
      then cat /tmp/local-ca/*.crt > /tmp/npm-ca.pem; \
      else cp /etc/ssl/certs/ca-certificates.crt /tmp/npm-ca.pem; fi

# Lockfile-aware install, so a dependency cannot drift between builds.
COPY web/package.json web/package-lock.json* ./
RUN --mount=type=secret,id=local_ca \
    ca=/tmp/npm-ca.pem; [ -s /run/secrets/local_ca ] && ca=/run/secrets/local_ca; \
    if [ -f package-lock.json ]; then NODE_EXTRA_CA_CERTS="$ca" npm ci; \
    else NODE_EXTRA_CA_CERTS="$ca" npm install; fi

COPY web/ ./

# The boundary tiers are committed as Brotli alone; write their plain and gzip copies so
# Caddy can serve whichever a client accepts (ADR-0041).
RUN node scripts/expand-boundaries.mjs

# tsc --noEmit runs as part of `npm run build`: a type error fails the image
# build rather than shipping. ES1 is enforced here as well as in CI.
RUN npm run build


# ---------------------------------------------------------------------------
FROM caddy:2-alpine AS runtime

COPY --from=build /build/dist /srv
COPY Caddyfile /etc/caddy/Caddyfile
# The edge profiles (ADR-0033): `direct` adds no host, `cloudflare` adds the link and
# dashboard hosts. The Origin CA certificate is never in the image: it is mounted at
# /etc/caddy/origin/ by docker-compose.yml from secrets/cf-origin/.
COPY caddy/edge/ /etc/caddy/edge/

# 80 and 443 for HTTP/1.1 and HTTP/2; 443/udp for HTTP/3.
EXPOSE 80 443 443/udp

# Fail the image build on a malformed Caddyfile rather than serving a half-configured
# edge. The default profile is validated in full; the Cloudflare profile is adapted
# (parsed and translated, which catches every syntax and directive error) because the
# certificate it names exists only on the host that mounts it. `tl deploy` validates it
# in full there, with the real files, before replacing the running Caddy.
#
# Validating provisions the `localhost` site's TLS, which generates Caddy's internal CA --
# root and intermediate PRIVATE keys -- under XDG_DATA_HOME. Left at /data, they were baked
# into the image, which is public on Docker Hub (ERRORS E102). A scratch directory, removed
# in the same layer, keeps /data and /config empty; `tl release` checks they are.
RUN export XDG_DATA_HOME=/tmp/caddy-validate XDG_CONFIG_HOME=/tmp/caddy-validate \
 && caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile \
 && TRACELET_EDGE_PROFILE=cloudflare TRACELET_LINK_HOST=go.example.com \
    TRACELET_DASHBOARD_HOST=tracelet.example.com \
    caddy adapt --config /etc/caddy/Caddyfile --adapter caddyfile > /dev/null \
 && rm -rf /tmp/caddy-validate

CMD ["caddy", "run", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile"]
