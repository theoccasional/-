# 黄昏象棋 · 云引擎后端（Pikafish 2026-09-25）

本目录是云引擎服务端：`server.py`（FastAPI + WebSocket UCI）+ `engine/pikafish`（Linux ELF）+ `engine/pikafish.nnue`。

> GitHub 只能存文件/代码，不能直接运行这个引擎；要得到 `wss://…/uci` 地址，请把本目录部署到一台 Linux 服务器或容器平台（Dockerfile 已备好）。

## 启动（本机/服务器 Docker）

```bash
cd cloud-engine
docker build -t huanghun-cloud-engine .
docker run -d --restart unless-stopped -p 8080:8080 \
  -e ACCOUNT=你的账号 -e PASSWORD=你的密码 \
  -e CLIENT_KEY= -e ADMIN_TOKEN=你自己设的管理口令 \
  -v $(pwd)/data:/srv/data \
  --name huanghun-cloud-engine huanghun-cloud-engine
```

App 端「云端引擎网址」填 `wss://你的域名或地址/uci`（路径结尾必须是 `/uci`），再填账号密码即可。

## 环境变量

| 变量 | 说明 |
| --- | --- |
| `ACCOUNT` / `PASSWORD` | 连接云引擎的账号密码 |
| `CLIENT_KEY` | 可选客户端密钥；留空不校验 |
| `ADMIN_TOKEN` | `/api/status` 管理口令 |
| `DEVICE_LOCK` | `false` 或 `true`；开启后只认首次登记设备 |
| `MAX_SESSIONS` | 同时连接的会话上限，默认 8 |

## 直接取引擎/权重文件

- https://raw.githubusercontent.com/theoccasional/-/main/cloud-engine/engine/pikafish
- https://raw.githubusercontent.com/theoccasional/-/main/cloud-engine/engine/pikafish.nnue
