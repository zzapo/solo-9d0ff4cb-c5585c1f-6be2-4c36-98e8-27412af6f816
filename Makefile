# fw-diag — 六槽滤光轮换片接班诊断
# 构建 Linux ELF 台架样例 + 运行 Python 诊断 API / 自检

# 注意: GNU make 内置默认 CC=cc, 而部分环境的 cc 是受限包装器,
# 这里显式指定 gcc; 仍可用 `make CC=clang` 从命令行覆盖。
CC      := gcc
CFLAGS  ?= -std=c11 -O2 -Wall -Wextra -Wpedantic -pthread
LDFLAGS ?=
BIN      := bin/fwdiag
SRC      := c/fwdiag.c

PYTHON   ?= python3

.PHONY: all build clean check check-sampling test run api verify

all: build

build: $(BIN)

$(BIN): $(SRC)
	mkdir -p bin
	$(CC) $(CFLAGS) $(SRC) -o $@ $(LDFLAGS)
	@file $@
	@$@ version

# 直接跑三场景验收矩阵 (不启动 HTTP 服务)
check: $(BIN)
	$(PYTHON) scripts/check_matrix.py --start-slot 5 --move-ms 250

# 采光/换片争用规范三连 (读优先 400 / 封口 400 / 封口 120)
check-sampling: $(BIN)
	$(PYTHON) scripts/check_sampling.py

# Python 集成测试 (会真实拉起 ELF 进程)
test: $(BIN)
	$(PYTHON) -m unittest discover -s tests -v

# 一键端到端自检: 编译 + 矩阵 + 起 API + HTTP 验收
verify: $(BIN)
	bash scripts/verify.sh

# 启动诊断 API (默认监听 8000 与 8080)
run api: $(BIN)
	$(PYTHON) run_server.py

clean:
	rm -f $(BIN)
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	find . -type f -name '*.pyc' -delete
