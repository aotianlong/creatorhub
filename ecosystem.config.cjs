/**
 * PM2 进程定义：托管 ./start.sh 启动的 CreatorHub 本地服务。
 *
 *   pm2 start ecosystem.config.cjs      # 启动
 *   pm2 logs creatorhub                 # 查看日志
 *   pm2 restart creatorhub --update-env # 重启
 *   pm2 save                            # 固化进程列表
 */
const fs = require('fs');
const path = require('path');

const ROOT = __dirname;
const LOG_DIR = path.join(ROOT, 'logs');

fs.mkdirSync(LOG_DIR, { recursive: true });

module.exports = {
  apps: [
    {
      name: 'creatorhub',
      script: path.join(ROOT, 'start.sh'),
      // PM2 托管下不自动弹浏览器，避免每次重启都抢焦点
      args: '--no-open --skip-install',
      cwd: ROOT,
      // start.sh 自带 shebang 且可执行，直接运行，避免 PM2 用 node 去解释
      interpreter: 'none',
      autorestart: true,
      watch: false,
      max_restarts: 10,
      restart_delay: 5000,
      min_uptime: 10000,
      exp_backoff_restart_delay: 1000,
      kill_timeout: 10000,
      out_file: path.join(LOG_DIR, 'pm2-out.log'),
      error_file: path.join(LOG_DIR, 'pm2-error.log'),
      merge_logs: true,
      log_date_format: 'YYYY-MM-DD HH:mm:ss',
      env: {
        PYTHONUTF8: '1',
        PYTHONUNBUFFERED: '1',
        PYTHONIOENCODING: 'utf-8',
        CREATORHUB_LOG_DIR: LOG_DIR,
        // 有头发布需要 X：用 Xvfb :99（-ac 免鉴权），避免 mutter XAUTHORITY 对不上
        DISPLAY: ':99',
        XAUTHORITY: '',
      },
    },
  ],
};
