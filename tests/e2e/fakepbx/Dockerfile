# Stand-in for a FusionPBX server: Postgres with the used tables, and the restricted sshd.
FROM postgres:17-alpine
RUN apk add --no-cache openssh-server \
    && adduser -D -s /sbin/nologin callmonitor \
    && echo 'callmonitor:*' | chpasswd -e
COPY callmonitor-sshd.conf /etc/ssh/sshd_config.d/callmonitor.conf
RUN grep -q '^Include /etc/ssh/sshd_config.d/' /etc/ssh/sshd_config \
    || sed -i '1i Include /etc/ssh/sshd_config.d/*.conf' /etc/ssh/sshd_config
COPY schema.sh /docker-entrypoint-initdb.d/schema.sh
COPY start.sh /start.sh
ENTRYPOINT ["/bin/sh", "/start.sh"]
