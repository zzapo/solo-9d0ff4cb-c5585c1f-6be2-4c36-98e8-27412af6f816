# syntax=docker/dockerfile:1
#
# FW 六槽滤光轮换片 · 接班诊断服务
# 多阶段构建: builder 用 gcc 把 c/fwdiag.c 编译成 Linux ELF 台架样例;
# runtime 用精简 Python 镜像运行零第三方依赖的标准库 JSON API。

# ---------- stage 1: 编译 ELF 台架 ----------
FROM gcc:12-bookworm AS builder
WORKDIR /build
COPY c/fwdiag.c ./fwdiag.c
RUN gcc -std=c11 -O2 -Wall -Wextra -Wpedantic -pthread fwdiag.c -o fwdiag \
    && file fwdiag \
    && ./fwdiag version

# ---------- stage 2: 诊断 API 运行时 ----------
FROM python:3.11-slim-bookworm AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    FWDIA_HOST=0.0.0.0 \
    FWDIA_PORTS=8000,8080

WORKDIR /app

# Python 诊断服务 (仅用标准库, 无需 pip 安装任何依赖)
COPY run_server.py ./run_server.py
COPY src ./src
COPY examples ./examples

# 上一阶段编译出的真实 Linux ELF 台架
COPY --from=builder /build/fwdiag ./bin/fwdiag

RUN chmod 0755 /app/bin/fwdiag \
    && /app/bin/fwdiag version \
    && useradd --create-home --uid 10001 fw \
    && chown -R fw:fw /app

USER fw

EXPOSE 8000 8080

HEALTHCHECK --interval=5s --timeout=4s --start-period=3s --retries=12 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3)" || exit 1

CMD ["python3", "run_server.py"]
