# Spark Web 独立客户端

面向桌面端「纸质书桌 + 宽阔留白 + 整页沉浸阅读」设计的独立 Web 客户端（React 19 + TypeScript + Vite），通过同源代理仅以 HTTP API 与 Spark 后端（默认 `http://127.0.0.1:8760`）通信。

## 前置条件

先在仓库根目录启动 Spark 后端服务：

```bash
python3 spark.py
```

## 本地开发（热更新）

```bash
cd web
npm install
npm run dev
```

开发服务器默认监听 `http://127.0.0.1:5173`，并将 `/api`、`/read`、`/summit/api`、`/insight/api`、`/review/api` 等请求自动代理至后端。

## 生产构建与独立端口运行

```bash
cd web
npm run build
npm start
```

独立静态托管与安全代理默认运行在 `http://127.0.0.1:8761`。支持环境变量：

- `SPARK_WEB_HOST`：监听地址，默认 `127.0.0.1`
- `SPARK_WEB_PORT`：监听端口，默认 `8761`
- `SPARK_SERVER_URL`：Spark 后端地址，默认 `http://127.0.0.1:8760`
- `SPARK_API_TOKEN`：可选 Bearer Token，自动附带到上游请求头

## 检查与测试

```bash
cd web
npm run typecheck
npm test
npm run build
```
