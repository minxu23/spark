"""/api/v1/：给各个客户端的接口（docs/电脑端演进方案.md 决定 8；约定见 docs/api-v1.md）。

- app：按入口做 Flask 应用（create_app），含鉴权、版本协商、幂等键、统一错误格式；
- errors：统一错误格式；
- sandbox：路径沙箱；
- idempotency：Idempotency-Key 存储；
- credentials：设备令牌、自签证书、证书指纹；
- device：设备入口的 TLS 服务；
- sync：同步接口（D3）：文件树、下载、批量下载、推送、上传附件、删除、阅读记录。
"""
