# Telegram 智能记账机器人（Wispbyte 网页版）

## 文件
- `app.py`：网页后台 + Telegram Bot
- `requirements.txt`：Python 依赖
- `.env.example`：环境变量模板

## Wispbyte 部署
1. 上传 `app.py`、`requirements.txt`。
2. 在服务器文件管理器中新建 `.env`（不是 `.env.txt`），内容参考 `.env.example`。
3. 安装依赖：`pip install -r requirements.txt`
4. 启动命令：`python app.py`
5. 服务监听 `0.0.0.0:11267`。在 Wispbyte 分配的端口必须与 `PORT` 一致。
6. 打开服务器提供的地址，登录后填写 Bot Token，再启动机器人。

## 首次使用
1. 用网页密码登录后台。
2. 在“运行控制”填写 Bot Token，选择每 5 小时或每 10 小时自动安全重启，保存。
3. 点击“启动 Bot”。
4. 在 Telegram 中让用户向机器人发送 `/start`，取得用户 ID。
5. 在网页“权限管理”添加该用户到白名单；需要清账的用户还要设为管理员。

## 记账格式
- `+100#收入`
- `-20#支出`
- `*2`：将当前总额乘以 2
- `/2`：将当前总额除以 2

## 重要说明
- 本版本新建 `accounting.db`，不会自动读取旧程序中未知结构的数据库。
- 请先测试记账格式和权限，再用于正式账目。
- Bot Token 只填写在自己的网页后台，不要发给他人。
- 定时维护会停止旧轮询并重新建立连接；如果网络异常会继续尝试恢复。
