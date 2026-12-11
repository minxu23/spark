// 本机云端环境的网页进程（cloud/deploy/scripts/local-dev.sh 起它）。
// 提供 dist-cloud 里的云端网页，/cloud-api 转给本机的云端接口。只听 127.0.0.1。
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import { createAppServer } from './server.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));
const port = Number(process.env.SPARK_LOCAL_WEB_PORT || 0);
const cloudUrl = process.env.SPARK_CLOUD_URL || '';
const hostHeader = process.env.SPARK_LOCAL_CLOUD_DOMAIN || '';
if (!port || !cloudUrl || !hostHeader) {
  console.error('缺 SPARK_LOCAL_WEB_PORT、SPARK_CLOUD_URL 或 SPARK_LOCAL_CLOUD_DOMAIN');
  process.exit(2);
}
const server = createAppServer({
  distDir: path.join(here, 'dist-cloud'),
  upstreamUrl: 'http://127.0.0.1:1',   // 只给云端网页用，不转发 Spark Server 的接口
  cloudUrl, cloudLocalDev: true, cloudHostHeader: hostHeader,
});
server.listen(port, '127.0.0.1', () => console.log(`本机云端网页 http://127.0.0.1:${port}/cloud.html → ${cloudUrl}`));
