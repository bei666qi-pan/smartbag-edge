# SmartBag Edge · 智能书包

**说一句“小乐，进入专注模式”，让书包听懂指令。** 家长也可以在网页上发一条消息，交给书包朗读。

[本地启动](#本地启动) · [Jetson 语音助手](voice/README.md) · [设备联动](#设备联动) · [AGPL-3.0-only](LICENSE)

| 场景 | 处理方式 |
| --- | --- |
| 语音控制 | Jetson 在本地完成唤醒和识别。专注模式等常用指令直接发往控制板，普通问题交给本地千问模型。 |
| 家长留言 | 家长登录控制台并发送短消息，Jetson 收到后排队朗读。控制板单独回传执行结果。 |
| 状态查看 | 控制台分别显示控制板和语音助手的在线状态。接入传感器后可查看电量、温湿度和位置。 |

仓库包含 [Next.js 控制台](web)、[Jetson 语音程序](voice) 和 [Mosquitto 示例配置](web/broker)。控制板固件、模型权重、录音和设备凭据需自行准备。没有硬件也可以登录控制台和运行离线测试。

## 本地启动

准备 Node.js 22 或更高版本，以及 Docker Compose。已有本地 Redis 时可跳过启动 Redis 的命令。

```sh
git clone https://github.com/bei666qi-pan/smartbag-edge.git
cd smartbag-edge
docker compose up -d redis
cd web
cp .env.example .env.local
npm ci
npm run dev
```

打开 [本机控制台](http://127.0.0.1:3000/login)，选择「注册」。首次启动时设备离线，位置页等待有效的 GPS 坐标。只体验控制台无需配置地图或模型服务。

- 实时数据用 MQTT 推送，刷新页面时优先读取 Redis 中最近一次设备状态。
- 地图需要在 `web/.env.local` 填入高德 JS API 的浏览器端配置。相机上传使用服务端 `DEVICE_TOKEN`。
- 文本和图像分析可选配兼容 OpenAI 接口的服务。配置项见 [Web 环境变量示例](web/.env.example)。修改后重启开发服务。

## 设备联动

在仓库根目录复制 `web/broker/.env.example` 为 `web/broker/.env`，分别为控制板、Jetson 和服务端设置独立密码。执行 `docker compose --profile iot up -d --build broker` 启动本机测试代理。

| 使用方 | 配置 |
| --- | --- |
| Web 服务端 | 在 `web/.env.local` 设置 `MQTT_SERVER_URL`，使用 `server` 账号和 URL 编码后的密码连接本机 1883 端口。 |
| 浏览器 | 将 `NEXT_PUBLIC_MQTT_URL` 设为 `ws://127.0.0.1:9001/mqtt`。浏览器只订阅数据，设备指令由服务端校验会话后发送。 |
| Jetson | 在 `voice/.env` 设置 `IOT_ENABLED=1` 和代理地址，使用 `jetson` 账号。异机接入请使用受保护的专网或隧道。 |
| 控制板 | 使用 `bag01` 账号，按下表实现订阅和上报。 |

所有主题均以 `v5/bag/` 开头。

| 主题后缀 | 数据流 | 示例载荷 |
| --- | --- | --- |
| `sensors` | 控制板 → 控制台 | `{"battery":86,"temp":24,"humid":50}` |
| `cmd` | Web → 控制板与 Jetson | `{"id":"demo-1","action":"screen_text","value":"放学见"}` |
| `cmd/ack` | 控制板 → 控制台 | 由控制板回传与指令对应的回执 |
| `voice/cmd` | Jetson → 控制板 | `{"action":"mode_switch","value":"focus_mode","src":"jetson_voice"}` |
| `voice/status` | Jetson → 控制台 | `{"status":"online"}` |

**隐私边界**　示例面向单个可信家庭或本机开发。注册账号共享同一台设备，测试代理允许本机匿名只读订阅。Redis、Web 和代理端口均应限制在可信环境内。接入真实设备前，请关闭公开注册，配置设备访问隔离、加密传输和独立的订阅授权。不要把密码或模型密钥填入 `NEXT_PUBLIC_*`。

## 开发与测试

```sh
# 在 web/ 中
npm run lint
npm run typecheck
npm run build

# 在 voice/ 的 Python 虚拟环境中
python -m pip install -r requirements-test.txt
python -m pytest -q
```

默认测试覆盖唤醒词、对话上下文和消息协议。真机性能测试需要单独启用，见 [语音助手配置](voice/README.md)。在仓库根目录执行 `docker compose --profile iot down` 可停止示例服务。

## 许可证

本项目原创代码采用 [GNU AGPL v3.0](LICENSE)（`AGPL-3.0-only`）。第三方组件见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。模型和外部服务适用各自的使用条款。
