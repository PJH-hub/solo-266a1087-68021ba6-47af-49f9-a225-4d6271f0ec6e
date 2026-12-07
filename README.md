# 上联拥塞 ECN 对照台

一条限速上行出口上的队列仿真：用同一发包计划各跑一轮尾丢与 ECN，供网管判断启用
ECN 对新旧设备的影响。

## 启动

```bash
docker compose up --build
```

页面地址 <http://localhost:8080>；健康检查 `GET /healthz`。
不想用容器时：`pip install -r requirements.txt && python app.py`（默认 8080）。

## 页面能做什么

| 旋钮 | 含义 |
| --- | --- |
| 出口速率 | 出口链路每秒可出队包数 |
| 缓冲上限 | 队列最多排队的包数 |
| 拥塞门限 | 队列达到该深度即判定拥塞（须 ≤ 缓冲上限） |
| 回显时延 | 打标包送达后，回显到发送端所需时间 |

两条内置样例流（固定发包计划、确定性逐包抖动，两轮完全相同）：

* **新设备（支持 ECN）**：初始 650 包/秒，共 80 包；
* **旧设备（不支持 ECN）**：初始 650 包/秒，共 80 包。

## 判定规则

* 尾丢：只在队满时丢新到包。
* ECN：占用（含即将入队的包）达到门限时，支持的包打标入队；不支持的包在门限处丢弃；
  队满时仍丢新到包。
* 只有「打标且送达」的包产生回显；发送端收到回显后该流速率减半，同一流两次降速至少
  相隔一个回显时延（同一窗口内的回显计入“忽略”）。

页面展示首达门限时点、两轮缓冲区曲线、两轮各流的出队/丢包/速率变化，以及拥塞区间
明细。

## 结构

```
app.py               Flask 页面与 JSON API
simulator.py         离散事件队列仿真（尾丢 / ECN）
templates/index.html 页面
static/app.js        图表与交互
static/style.css     样式
tests/test_simulator.py  自测（python tests/test_simulator.py）
```

## 自测

```bash
python tests/test_simulator.py
```
