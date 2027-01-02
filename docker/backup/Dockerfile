FROM postgres:16-alpine

RUN apk add --no-cache aws-cli openssl curl tzdata

WORKDIR /app
COPY scripts/backup_db_b2.sh /usr/local/bin/backup_db_b2.sh
RUN chmod +x /usr/local/bin/backup_db_b2.sh

# Default: daily at 02:00 UTC (03:00 WAT)
ENTRYPOINT ["/bin/sh", "-c", "echo \"${BACKUP_CRON_SCHEDULE:-0 2 * * *} /usr/local/bin/backup_db_b2.sh >> /proc/1/fd/1 2>&1\" > /etc/crontabs/root && exec crond -f -l 2"]
