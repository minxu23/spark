"""Spark Cloud 的管理后台（云端第 2 步方案第 4 节）。单独一个进程，只听 127.0.0.1，经 SSH 隧道用。

- app.py：Flask 应用，默认拒绝；只有登录页和样式表不要登录。
- guard.py：Host、Origin、CSRF、Cookie 的规则（只用标准库）。
- auth.py：管理员登录、退出、每次请求核对身份。
- server.py：起进程（127.0.0.1，端口来自配置，默认 8781）。

接口进程（cloud/api/）不导入这里；这里不导入 cloud/processing/、cloud/worker/（tests/test_cloud_boundary.py）。
"""
