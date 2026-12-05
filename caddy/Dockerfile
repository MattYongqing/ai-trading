# Caddy with the Cloudflare DNS module, so it can get a real Let's Encrypt certificate
# for names that only exist on your network (DNS-01 challenge; no ports opened).
FROM caddy:2-builder AS build
RUN xcaddy build --with github.com/caddy-dns/cloudflare

FROM caddy:2
COPY --from=build /usr/bin/caddy /usr/bin/caddy
COPY Caddyfile /etc/caddy/Caddyfile
