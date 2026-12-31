# Virtual Library Rust 单二进制多阶段构建（目标：x86_64 Linux 精简镜像）
FROM rust:slim-bookworm AS builder
ARG HTTP_PROXY
ARG HTTPS_PROXY
ARG NO_PROXY=localhost,127.0.0.1
ENV HTTP_PROXY=$HTTP_PROXY HTTPS_PROXY=$HTTPS_PROXY NO_PROXY=$NO_PROXY
WORKDIR /build
RUN apt-get update && apt-get install -y --no-install-recommends pkg-config libssl-dev ca-certificates && rm -rf /var/lib/apt/lists/*
COPY Cargo.toml ./
COPY crates ./crates
RUN cargo build --release --bin vl-server

FROM debian:bookworm-slim
ARG HTTP_PROXY
ARG HTTPS_PROXY
ENV HTTP_PROXY=$HTTP_PROXY HTTPS_PROXY=$HTTPS_PROXY
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl && rm -rf /var/lib/apt/lists/*
ENV HTTP_PROXY= HTTPS_PROXY=
WORKDIR /app
COPY --from=builder /build/target/release/vl-server /usr/local/bin/vl-server
# 100% 原样复用 v3.5.90 静态前端（经典 index.html + Vue 3 v3/）
COPY static ./static
ENV VL_BIND_ADDR=0.0.0.0:8000 \
    VL_STATIC_DIR=/app/static
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8000/api/v1/health || exit 1
ENTRYPOINT ["/usr/local/bin/vl-server"]
