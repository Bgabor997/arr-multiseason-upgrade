FROM python:3.13-alpine
LABEL org.opencontainers.image.source=https://github.com/Bgabor997/arr-multiseason-upgrade
ARG VERSION=dev
ENV VERSION=$VERSION
COPY arr_multiseason_upgrade.py /app/
RUN python /app/arr_multiseason_upgrade.py --test && mkdir /data && chown 65534:65534 /data
USER 65534
VOLUME /data
ENTRYPOINT ["python", "/app/arr_multiseason_upgrade.py"]
