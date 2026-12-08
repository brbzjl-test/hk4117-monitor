# HK4117 Monitor — 海康 TB4117 红外热成像测温与自动监测

适用于海康 / HIK `TB-4117-3/S`（USB `2bdf:0101`）的 macOS 本地热成像程序。

它读取相机内部标定后的 `120×160 float32` 摄氏温度矩阵，不从伪彩色或灰度图猜测温度。新固件使用约 23 FPS 的 FRMI 温度流，旧固件自动回退到 2046 辐射抓拍。

HK4117 Monitor is a local Python thermal camera viewer and temperature monitor for the HIK / Hikvision TB-4117-3/S on macOS. It reads factory-calibrated per-pixel Celsius values over HCUSB/UVC, using the FRMI temperature stream with command-2046 radiometric capture as a fallback. Features include region-of-interest (ROI) thermometry, continuous viewing, scheduled sampling, temperature alarms, SQLite history, and timestamped PNG / ZIP / CSV export. It is a surface-temperature tool, not a medical thermometer or a substitute for infant supervision.

项目地址：[brbzjl-test/hk4117-monitor](https://github.com/brbzjl-test/hk4117-monitor)。检索名称：`HK4117`、`TB4117`、`TB-4117`、`TB-4117-3/S`、`海康热成像`、`红外测温`、`thermal camera`、`radiometric temperature`、`FRMI`、`HCUSB`、`ROI thermometry`。

## 项目速览 / Project facts

| 项目 | 说明 |
| --- | --- |
| 已验证设备 | HIK / 海康 TB-4117-3/S，USB VID:PID `2bdf:0101` |
| 测温数据 | 120 列 × 160 行，逐像素 `float32` 摄氏温度；来自相机标定数据 |
| 采集协议 | USB / UVC 扩展单元 HCUSB；FRMI 高速温度流；命令 2046 兼容抓拍 |
| 帧率 | 已测试设备的 FRMI 流约 20–24 FPS；兼容抓拍较慢，网页绘图频率与采流频率不同 |
| 支持环境 | macOS、Python 3.10+；Windows / Linux 未验证，启动脚本和系统报警依赖 macOS |
| 依赖 | PyUSB、libusb-package、Pillow；前端使用原生 HTML / JavaScript，无前端构建步骤 |
| 两种模式 | 手动连续查看；自动间歇采样、保存记录和报警 |
| 区域测温 | 拖动框选 ROI，框内自动调色，框外灰度；温度统计与自动报警使用相同区域 |
| 数据保存 | 本机 SQLite 保存历史和每轮首张 PNG；支持日期筛选及照片 ZIP 批量下载 |
| 网页入口 | `http://127.0.0.1:4117/`，服务仅接受本机监听地址 |

同样标注“4117”的设备不一定具有相同协议；兼容性以 USB 标识、固件和实际温度数据为准。

## 使用

需要 macOS、Python 3.10 或更新版本及 USB 连接的相机。下载源码 ZIP 后先解压，再打开其中的 `run.command`；若提示没有执行权限，在项目目录运行 `chmod +x run.command`。

1. 关闭 Photo Booth、视频会议等正在使用相机的软件。
2. 双击 `run.command`。
3. 首次运行会安装三个 Python 依赖；随后 macOS 会要求管理员密码以取得 USB 接口访问权。
4. 浏览器会自动打开 <http://127.0.0.1:4117/>。

也可以从源码启动：

```bash
git clone https://github.com/brbzjl-test/hk4117-monitor.git
cd hk4117-monitor
./run.command
```

启动脚本会创建 `.venv` 并安装依赖。已有虚拟环境时直接使用；首次创建环境可通过 `HK4117_PYTHON=/path/to/python3 ./run.command` 指定 Python。关闭程序可在运行窗口按 `Control-C`。

程序运行期间会阻止 Mac 因空闲而睡眠，但不会阻止合盖睡眠。夜间监控时请接通电源并保持屏幕上盖打开；显示器本身仍可熄灭。

默认显示物体表面温度：程序会临时关闭相机的“人体体温补偿”，并在退出时恢复原设置。需要人体筛查补偿值时可运行：

```bash
sudo .venv/bin/python -m hk4117.server --body-compensation --open-browser
```

## 两种模式

- **手动测量**：和最初版本一样，持续打开相机并实时显示温度，适合现场观察、点击测温和保存热图。
- **自动监测**：定时启停相机温度流，保存历史曲线并执行报警，适合夜间监护。

模式可以在网页的“监控与报警设置”中随时切换。从手动切到自动时会立即进行第一轮采样。

## 选择测温范围

点击热图上方的“框选测温范围”，在图上按住并拖动，松开即保存。也支持触屏拖动。选择范围会保留到下次启动；“恢复全画面”可清除选择。

手动模式和自动模式的最高、最低、中心、平均温度均使用选定区域。自动采样的平均最高温度、峰值和两级高温报警同样只统计框内，框外的热源不会参与判断。逐像素 CSV 仅导出所选区域。热图保留全景并以绿框标明范围，最高/最低标记也来自框内。

框内颜色按框内最低至最高温度自动调整，框外以灰度背景显示，因此框外高温不会压暗框内画面。实时画面、下载图片和新保存的采样首张照片均使用此效果；已有历史照片保持原样。恢复全画面后，整幅图恢复彩色测温显示。调色只影响显示，不改变温度数值。

一轮自动采样开始后会锁定范围，结束后可修改，避免一条记录混合不同区域。更换区域会重置连续危险计数，已触发的报警仍需手动确认。历史记录、导出历史 CSV 和首张照片保留当时的范围；旧记录视为全画面。

## 自动间歇监控

默认启动后立即采样一次，之后每 30 分钟启动温度流、连续采样 60 秒，再停止相机视频流。每条历史记录包含：

- `分钟平均最高温度`：每帧先找测温范围内最高温度，再对采样时段内所有帧的最高值求平均
- `分钟绝对峰值`：实际采样时段内出现过的最高温度（时长可修改，不一定是一分钟）
- 采样时间、帧数和数据模式
- 本次采样收到的第一张有效热图及拍摄时间（定时采样和“立即采样”均支持）

间隔、时长和报警阈值都可在网页中修改。历史保存在本机 `data/temperature_history.sqlite3`，设置保存在 `data/monitor_config.json`。

每轮采样完成时，第一张热图以 PNG 格式与温度记录一起写入历史数据库。右侧“自动监测记录”提供缩略图、查看首张照片和下载 PNG 入口。旧记录不会补造照片，显示“未保存照片”；删除记录时，对应照片也会删除。手动持续测量仍可通过“保存当前热图”自行保存。

选择温度曲线的开始、结束时间，点击“批量下载照片”，即可将该范围内的采样照片下载为 ZIP。范围与历史曲线一致，按采样结束时间筛选；没有照片的记录自动跳过。解压后的图片及单张历史照片下载均使用拍摄时间命名，例如 `hk4117_2026-12-06_08-23-15_sample-21.png`（电脑本地时间，末尾编号防止同秒照片重名）。下载不会删除历史记录。

## 报警

- 自动监测采样期间，任意温度帧的区域最高温度达到“最高温度直接报警”阈值：立即报警
- 分钟平均最高温度连续达到危险阈值：默认连续 2 条记录后报警
- 报警时循环播放 Mac 系统声音、显示 macOS 通知和网页全屏警告，直到手动确认
- 网页提供“启用声音通知”和“测试报警”按钮，睡前应测试一次

如果浏览器没有声音权限，后台的 Mac 系统声音仍会尝试播放。请确认 Mac 音量足够、未连接到错误的蓝牙音频设备，且整机没有进入睡眠。

## 功能

- 相机标定的逐像素摄氏温度，而非灰度换算
- 新固件优先使用 FRMI 高速温度流（实机能力约 20–23 FPS）
- 不支持高速流时自动恢复设置并回退到 2046 辐射抓拍
- 热图和最高、最低、中心温度
- 点击测温范围内的位置读取对应传感器像素温度
- 保存热图 PNG 和测温范围内的温度矩阵 CSV（未框选时为全画面）
- 按起止时间查看历史曲线，并导出曲线 PNG 或历史 CSV
- 曲线右侧按时间列出自动监测记录，包括一分钟平均最高温度和绝对峰值
- 可删除单条历史记录，或删除所选时间范围内的全部记录（删除前会再次确认）
- 显示相机当前发射率和测距设置（固件支持时）
- 仅监听本机 `127.0.0.1`，不会把画面发送到网络

## “正确温度”的边界

数值来自相机原厂标定算法，但实际测量准确度仍取决于发射率、距离、反射温度、目标是否充满像素，以及相机的 FFC 快门校正。默认关闭人体补偿后读数适合一般物体表面；人体筛查模式会对皮肤温度进行额外补偿，不能用于一般物体。

低发射率物体（亮金属、玻璃等）会强烈反射环境红外，不能只靠软件得到可靠绝对温度。可在目标表面贴一小块黑色电工胶带，等待其达到同温后测量胶带区域。

热像仪画面最高温度不是房间空气温度，也不是宝宝的核心体温。它只能作为辅助监控，不能替代成人看护、独立室温计或医用体温计。安全睡眠资料通常建议宝宝房间保持约 16–20°C，并通过胸口或颈后是否发热、出汗来判断是否过热；30 分钟间歇采样可能漏掉快速变化，担心时应缩短采样间隔并直接查看宝宝。

## 代码导航 / Code map for AI and developers

| 需要了解或修改的内容 | 代码入口 |
| --- | --- |
| USB 设备连接、HCUSB 命令、FRMI / 2046 解码 | [hk4117/protocol.py](hk4117/protocol.py)：`HK4117`、`parse_stream_temperature_frame`、`parse_radiometric_payload` |
| 逐像素温度、区域最高/最低/平均值 | [hk4117/protocol.py](hk4117/protocol.py)：`RadiometricFrame.temperature_at`、`RadiometricFrame.stats` |
| ROI 坐标校验与像素边界 | [hk4117/region.py](hk4117/region.py)：`MeasurementRegion` |
| 伪彩色、框外灰度、PNG 与逐像素 CSV | [hk4117/render.py](hk4117/render.py)：`render_png`、`frame_csv` |
| 配置、SQLite 历史、首帧照片、批量 ZIP | [hk4117/monitor.py](hk4117/monitor.py)：`MonitorConfig`、`ConfigStore`、`HistoryStore` |
| 采样循环、两级报警、HTTP 路由 | [hk4117/server.py](hk4117/server.py)：`CameraWorker`、`ViewerHandler`、`main` |
| 网页、框选交互、温度曲线和下载按钮 | [static/index.html](static/index.html) |
| macOS 启动与防空闲休眠 | [run.command](run.command) |
| 协议参考项目及来源说明 | [THIRD_PARTY.md](THIRD_PARTY.md) |

阅读顺序建议：先看本 README 的温度含义和模式，再看 `RadiometricFrame` → `CameraWorker` → `HistoryStore` → 网页交互。直接访问 USB 前应停止当前监控实例，避免多个进程争用相机。

### 温度与时间字段的含义

- `temperatures[y * width + x]` 是像素 `(x, y)` 的摄氏温度；ROI 使用 `x0, y0, x1, y1` 归一化坐标（0–1），右下边界不包含在区域内，`null` 表示全画面。
- 每条记录的 `average_max` 是本轮各帧区域最高温度的平均；`peak_max` 是这些帧中的绝对最高温度，二者均不是区域内所有像素的平均温度。
- `started_at`、`ended_at`、`image_captured_at` 是 Unix 秒时间戳；历史筛选按 `ended_at`，图片文件名按 `image_captured_at` 的电脑本地时间。
- 自动采样期间锁定 ROI；更改区域会增加 `region_revision` 并重置连续危险计数，防止把不同区域的读数合并判断。
- PNG 是可视化图片，不携带可还原的完整测温矩阵。当前帧的数值使用 `/snapshot.csv` 获取；数据库未保存每帧的原始温度矩阵。

### 本地 HTTP 接口 / Local API

服务地址为 `http://127.0.0.1:4117`。POST 接口接受 JSON；起止时间参数使用 Unix 秒，范围两端均包含。接口实现以 [ViewerHandler](hk4117/server.py) 为准。

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/api/status` | 当前阶段、温度统计、帧率、配置和报警状态 |
| GET / POST | `/api/config` | 读取 / 更新监测配置 |
| POST | `/api/region` | 保存 ROI，JSON 字段为 `measurement_region` |
| POST | `/api/sample-now` | 自动模式立即启动一轮采样；结果中的 `started` 表示是否启动 |
| GET | `/api/temperature?x=60&y=80` | 读取范围内指定像素温度 |
| GET | `/frame.png`、`/snapshot.png`、`/snapshot.csv` | 当前图像、下载当前热图、当前范围温度矩阵 |
| GET | `/api/history?start=...&end=...` | 历史记录 JSON，最多 10,000 条 |
| GET | `/api/history.csv?start=...&end=...` | 历史汇总 CSV，使用同样的查询上限 |
| GET | `/api/history/{id}/first-frame.png?download=1` | 下载某轮采样首张照片 |
| GET | `/api/history-images.zip?start=...&end=...` | 下载范围内全部已保存照片，无照片时返回 404 |
| POST | `/api/alarm/ack`、`/api/alarm/test` | 确认 / 测试报警（测试会触发声音和提示） |
| POST | `/api/history/delete`、`/api/history/delete-range` | 删除单条或范围记录及关联照片，不可撤销 |

只读查看示例（程序已启动时）：

```bash
curl http://127.0.0.1:4117/api/status
curl http://127.0.0.1:4117/api/config
```

配置和历史首次启动时自动创建于 `data/`；该目录及 `.venv/`、`.env` 已从 Git 排除。仓库不包含使用者的热图、监测历史或本机配置。

## 常见问题 / Troubleshooting

| 现象 | 排查方向 |
| --- | --- |
| 相机未就绪 / 无温度流 | 关闭其他占用相机的软件，检查 USB 连接，通过 `run.command` 启动并完成管理员授权；查看页面错误信息和采集模式 |
| 帧率较低 | 查看 FRMI / 2046 模式；2046 是较慢的兼容方式。界面刷新有节流，页面刷新次数不代表采集帧数 |
| “立即采样”后没有新记录 | 记录在完整采样时段结束后保存；确认自动模式已启动采样，并等到本轮结束 |
| 无法框选 / 按钮变灰 | 按钮在热图上方；需要已有画面，且不处于连接或自动采样阶段 |
| 框外热源影响画面 | 框选区域后，框内按自身温度范围调色，框外显示灰度；温度数值不会因调色改变 |
| 锁屏后能否运行 | 可锁屏或熄屏；保持运行窗口、接通电源并避免合盖或手动休眠 |
| 修改代码后没有生效 | Python 后端修改需重启程序；网页修改刷新页面即可 |

## 测试 / Validation

Python 测试使用模拟帧和临时数据库，不需要连接相机：

```bash
.venv/bin/python -m unittest discover -s tests -v
```

覆盖协议解析、ROI 温度与着色、采样统计、连续报警、首帧保存、历史删除及带时间文件名的批量下载。可选浏览器交互检查见 [tests/check_region_ui.cjs](tests/check_region_ui.cjs)，需要 Node.js、可被 `require('playwright')` 找到的 Playwright 和已安装的 Google Chrome；脚本使用独立临时服务，不操作真实相机或生产历史。

协议资料来源见 [THIRD_PARTY.md](THIRD_PARTY.md)。
