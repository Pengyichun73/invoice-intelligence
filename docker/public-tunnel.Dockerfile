FROM invoice-intelligence-database-tunnel:local
COPY docker/public-tunnel.sh /usr/local/bin/public-tunnel
RUN chmod 755 /usr/local/bin/public-tunnel
ENTRYPOINT ["/bin/sh", "/usr/local/bin/public-tunnel"]
