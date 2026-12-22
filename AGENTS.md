# SmartBag Edge 开发约定

## 模块边界

- `web/app` 管理页面、服务端动作与 API。由 `web/lib/auth.ts` 校验 Redis 会话。浏览器只订阅，命令统一走 `/api/iot/cmd` 与 `web/lib/iot/mqtt-command.ts`。
- `web/lib/iot/redis-mqtt-daemon.ts` 镜像设备状态，`web/hooks/useMqttClient.ts` 接收实时更新，`web/store/useIoTStore.ts` 维护界面状态。语音助手与控制板分别判断在线状态。
- `voice/wake_assistant.py` 管理唤醒与会话，`voice/pipeline.py` 负责本地推理，`voice/cloud_services.py` 处理可选云端路由。MQTT 回调通过 `voice/iot_bridge.py` 排队，实际播放由主循环串行完成。
- 控制板独占 `cmd/ack`。Jetson 的控制消息使用 `voice/cmd`，避免触发 Web 指令回执。变更协议时同步修改代理 ACL、收发两端、README 及测试。

## 验收

- Web 在 `web/` 运行 `npm ci`、`npm run lint`、`npm run typecheck` 和 `npm run build`。检查无设备、会话失效和连接中断时的行为。
- 语音在 `voice/` 运行 `python -m pytest -q`。硬件和云端用例单独执行，区分离线测试与真机结果。
- 保持云端调用、对话上报和设备连接默认关闭。只提交空白配置模板和合成测试数据，不提交密钥、个人位置、影像、录音、模型或本机日志。
