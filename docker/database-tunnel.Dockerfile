FROM alpine:3.22
RUN apk add --no-cache openssh-client
COPY docker/database-tunnel.sh /usr/local/bin/database-tunnel
RUN chmod 755 /usr/local/bin/database-tunnel
ENTRYPOINT ["/bin/sh", "/usr/local/bin/database-tunnel"]
