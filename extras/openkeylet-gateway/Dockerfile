FROM rust:1-bookworm AS build
WORKDIR /src
COPY --from=okl . .
RUN cargo build --release --locked --no-default-features --manifest-path src-tauri/Cargo.toml

FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 ca-certificates \
 && rm -rf /var/lib/apt/lists/* && mkdir /data && chown 1000:1000 /data && chmod 700 /data
COPY --from=build /src/src-tauri/target/release/openkeylet /usr/local/bin/openkeylet
COPY gateway.py /app/gateway.py
ENV OPENKEYLET_DATA_DIR=/data HOME=/tmp
USER 1000:1000
CMD ["python3", "-I", "-u", "/app/gateway.py"]
