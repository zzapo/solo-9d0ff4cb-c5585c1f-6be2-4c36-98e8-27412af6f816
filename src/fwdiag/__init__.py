"""六槽滤光轮换片 — 接班诊断 + 采光换片争用诊断服务 (标准库, 无第三方依赖)。

模块:
  runner  — 编排 Linux ELF 台架 (bin/fwdiag) 的三场景交班试验
  sampling— 多路探头同槽采光与换片的读写锁争用试验
  jobs    — 异步 “先报转动中, 稍后查询终态” 任务管理
  server  — 基于 http.server 的 JSON 诊断 API
"""

__version__ = "1.1.0"

EOWNERDEAD = 130  # Linux x86_64 / glibc 下 errno.EOWNERDEAD 的实际值
ETIMEDOUT = 110   # Linux x86_64 / glibc 下 errno.ETIMEDOUT 的实际值
SLOTS = 6
START_SLOT = 5
TARGET_SLOT = (START_SLOT + 1) % SLOTS  # 5 -> 0 (六槽循环进位)

# 采光/换片争用
SWAP_ETIMEDOUT = ETIMEDOUT
SWAP_MODES = ("read-priority", "sealed")
SWAP_STEP_MS_DEFAULT = 200
SWAP_LIMIT_MS_DEFAULT = 400
