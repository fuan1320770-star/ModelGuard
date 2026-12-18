# Contributing to ModelGuard

感谢你愿意改进 ModelGuard。这个仓库以单机可运行、可演示为目标，提交前请尽量保持离线 Mock 路径可用。

## 开发环境

- Python 3.11+（CI 覆盖 3.11 / 3.12）
- Node.js 22+ 与 npm
- Docker（仅容器冒烟与 actionlint 需要）

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r backend\requirements-dev.txt

cd frontend
npm ci
cd ..
```

## 提交前门禁

本地门禁与 CI 完全一致：

```powershell
.\scripts\check.ps1
```

macOS / Linux / Git Bash：

```bash
./scripts/check.sh
```

它会依次执行：

1. `ruff check` 与 `ruff format --check`（`backend/`）
2. `pytest`（`backend/tests`）
3. `eslint --max-warnings=0`、`tsc --noEmit`、`vitest run`、`vite build`（`frontend/`）
4. `actionlint` 校验 `.github/workflows/`（本机有 Docker 时）

需要覆盖率时：

```powershell
cd backend
..\.venv\Scripts\python -m pytest --cov=app --cov-report=term-missing

cd ..\frontend
npm run test:coverage
```

## 代码约定

- 后端使用 Ruff 统一 lint 与格式（配置见 `backend/pyproject.toml`），行宽 120，双引号。
- 前端使用 ESLint 10 flat config + TypeScript 严格模式；不要引入未使用变量或 `any` 逃逸。
- 新增 API 时补充 `backend/tests/test_api.py` 或独立测试文件；新增纯函数时优先补单元测试。
- 演示数据必须保持确定性，不要依赖外部网络、真实密钥或系统时间以外的随机源。
- 禁止提交 `backend/data/`、`.env`、真实飞书 / 模型供应商凭据；测试中的密钥使用明显的假值。

## 提交与 PR

- 提交信息使用 Conventional Commits 前缀：`feat:`、`fix:`、`chore:`、`docs:`、`test:`、`ci:`。
- 一个 PR 聚焦一件事；包含行为变化时请同时更新 `docs/VALIDATION.md` 或相关文档。
- PR 描述中勾选已运行的本地门禁；涉及界面变化时附截图。
- CI 必须全绿（静态门禁、后端 3.11/3.12、前端、容器冒烟；`main` 推送还会发布 GHCR 镜像）。

## 安全

发现安全问题请不要开公开 Issue，按 [SECURITY.md](SECURITY.md) 的方式私密报告。
