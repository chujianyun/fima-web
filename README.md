# fima-web

零依赖的本地财务报销模拟系统，数据保存在 `data/fima.db`。首次启动会初始化 SQLite 用户：`wuming`，密码：`ai`。

```bash
python3 app.py
```

浏览器打开 http://127.0.0.1:8000 ，先登录再使用。除健康检查、登录、页面静态文件外，所有接口（含发票下载）都要求携带 `fima_session` Cookie。可通过 `FIMA_DB` 环境变量修改数据库位置。
