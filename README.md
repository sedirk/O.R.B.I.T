# O.R.B.I.T.

**Object Recognition, Binning, and Intelligent Tracking**

O.R.B.I.T. 是一个面向工作室、实验室和零件仓的半自动物品管理平台。它把 RGB-D/USB 摄像头、电子秤、本机/局域网/云端视觉语言模型、Homebox、PET 标签打印机和 RFID 读写器接到同一个网页 GUI 中，用一条可确认、可恢复、可追溯的流程完成入库和找物。

[v0.2.0 升级与恢复说明](docs/releases/v0.2.0.md) · [离线回归测试](#离线回归测试)

![O.R.B.I.T. 找物界面，使用模拟库存与设备](docs/assets/finder-demo.png)

当前版本的重点是两种模式：

- **入库**：拍照、框选、识别、人工编辑、写入 Homebox、打印 PET 标签、写入 RFID 标签。
- **找物**：通过 Homebox 文本检索和 RFID 盘点辅助定位已入库物品。
- **界面**：网页控制台默认使用明亮主题，也可切换并记住深色主题。

## 当前能力

- 网页控制台默认允许本机与同一物理局域网的 IPv4 设备访问。在顶栏「访问控制」里可复制地址、切换为仅本机或指定设备。
- 主相机用于俯拍识别和尺寸估算，当前优先支持 Intel RealSense D435i 的 RGB-D 数据。
- 辅助相机可配置为任意 USB 摄像头，用于补充侧面、品牌、型号和标签信息。
- 图像分割模式支持 `auto`、`scale`、`macro`、`full`、`furniture`，默认使用 `auto`。
- 支持自动框选加手动确认；识别前的最终框选由用户确认，避免把称盘、背景杂物或辅助视角误当作目标。
- 电子秤通过串口读取重量。采集时只采纳两秒内的稳定读数，人工修正与原始测量分开保留。
- AI 支持本机 Ollama、局域网 Ollama 和 OpenAI 兼容云端接口；GUI 可读取当前服务上的模型列表，并选择图像降采样策略。
- Homebox 支持登录、读取已有标签和位置、严格复用已有标签/位置、创建物品、上传照片、写入自定义字段。
- 若输入了 Homebox 中不存在的位置，GUI 会要求确认后再创建新位置，避免 Homebox 500 错误。
- 标签模块支持 40 mm x 20 mm PET 标签预览和打印：人读标签、AR/QR 标签、RFID EPC；预览使用与 TSPL 相同的 1-bit 点阵，并按黑色 PET、白色碳带显示物理成品效果。
- RFID 模块支持 E710/IE701 串口读写、盘点候选标签、单签隔离写入和连续回读校验。RSSI 仅用于辅助找物。
- 找物模式将 Homebox 数据库检索和 RFID 盘点拆成独立标签页，RFID 盘点不会覆盖数据库搜索结果。
- 每次 Homebox 入库和写标签会保存本地 `.orbit-intake.json` 记录，可在 GUI 中导入恢复当时的物品状态。

## 硬件拓扑

| 模块 | 当前测试设备 | 用途 |
| --- | --- | --- |
| 主相机 | Intel RealSense D435i | 俯拍 RGB-D、框选、尺寸估算、主图识别 |
| 辅助相机 | Logitech C270 或其他 USB 摄像头 | 侧面补充视角、品牌/型号/标签读取 |
| 电子秤 | RS232/USB 电子秤 | 稳定重量读取 |
| RFID | E710/IE701 读写板，CP210x USB-UART | EPC 读取、RSSI 盘点、EPC 写入 |
| 标签打印机 | TSC TTP-244 Pro | 40 mm x 20 mm PET 标签打印 |
| 数据后台 | Homebox | 物品、位置、标签、照片和字段管理 |
| AI 推理 | 本机 Ollama、局域网 GPU 主机或 OpenAI 兼容云端 API | 视觉语言模型识别 |

## 软件结构

| 路径 | 说明 |
| --- | --- |
| `VISION/web_gui.py` | 网页控制台后端，提供 HTTP API、状态轮询、任务执行和硬件控制 |
| `VISION/web/` | 网页控制台前端 |
| `VISION/lan_interfaces.py`、`VISION/lan_access.py` | 识别活动物理网卡和实际子网，执行访问策略 |
| `VISION/main.py` | 命令行入口，包含诊断、拍照、识别、称重、RFID 等命令 |
| `VISION/vision.py` | 图像采集、分割、框选、曝光补偿、尺寸估算和 AI 数据规范化 |
| `VISION/scale.py` | 电子秤串口读取 |
| `VISION/homebox.py` | Homebox API、资产绑定、详情与照片续作 |
| `VISION/inventory.py` | 库存分页索引、编号预留与本机 SQLite 操作记录 |
| `VISION/intake.py` | 待办字段校验、原始测量与人工修正 |
| `tests/` | 离线回归用例与测试依赖 |
| `VISION/labels.py` | 标签预览、TSPL 生成、打印、二维码和 RFID EPC 编码 |
| `VISION/rfid_e710.py` | E710/IE701 串口协议封装 |
| `VISION/start_web_gui.ps1` | Windows 一键启动网页 GUI |
| `VISION/add_web_gui_firewall_rule_admin.ps1` | 添加局域网访问防火墙规则 |
| `VISION/install_cp210x_driver_admin.ps1` | 安装 CP210x 串口驱动 |
| `VISION/start_ollama_vulkan.ps1` | 本机 Ollama/Vulkan 实验启动脚本 |
| `VISION/logs/` | 运行时图片、AI 结果和临时文件，默认不提交 |
| `VISION/intake_records/` | 入库恢复记录，默认不提交 |

## 环境安装

项目使用 Conda 环境：

```powershell
conda env create -f environment.yml
conda activate orbit
```

如果环境已存在：

```powershell
conda env update -f environment.yml --prune
conda activate orbit
```

## 运行配置

建议通过环境变量配置外部服务、串口和私人信息，不要把账号密码写进仓库。

```powershell
$env:HOMEBOX_URL = "http://127.0.0.1:3100"
$env:HOMEBOX_USERNAME = "<homebox account>"
$env:HOMEBOX_PASSWORD = "<homebox password>"

$env:OLLAMA_API_URL = "http://127.0.0.1:11434/api/chat"
$env:OLLAMA_MODEL = "gemma3:4b"

$env:ORBIT_AI_TARGET = "local" # local / lan / cloud
$env:ORBIT_CLOUD_PROVIDER = "openai" # openai / gemini
$env:ORBIT_AI_API_BASE = "https://api.openai.com/v1"
$env:ORBIT_AI_API_KEY = "<openai-compatible api key>"

$env:SCALE_PORT = "COM9"
$env:RFID_PORT = "COM3"

$env:ORBIT_OWNER_NAME = "<owner name>"
$env:ORBIT_OWNER_PHONE = "<owner phone>"
$env:ORBIT_LABEL_STOCK_COLOR = "#000000"
$env:ORBIT_LABEL_RIBBON_COLOR = "#FFFFFF"
```

启动脚本会查找 Conda 的 `orbit` 环境。自定义环境可在激活后运行 `$env:ORBIT_PYTHON = (Get-Command python).Source`。网页新输入的密码和密钥只保存在当前进程。旧配置可能保留同一服务的凭据，请妥善保管 `VISION/orbit_runtime.local.json`。

运行以下命令启动网页控制台。

```powershell
.\VISION\start_web_gui.ps1
```

或直接启动：

```powershell
python .\VISION\web_gui.py --port 8765
```

## 局域网与访问控制

在运行服务的电脑上打开 [本机控制台](http://127.0.0.1:8765)，点顶栏 **访问控制**。复制「生效网段」下的地址，在同一局域网的手机或另一台电脑上打开。启动脚本也会输出可用地址。

| 访问模式 | 可使用控制台的设备 |
| --- | --- |
| 同网段设备（默认） | 本机，以及与接收请求的物理网卡处在同一 IPv4 子网内的设备 |
| 仅本机 | 使用本机回环地址访问的设备 |
| 同网段内指定 IPv4 | 本机与指定设备，每行填写一个同网段 IPv4 地址。分配地址改变后需同步更新名单 |

只有本机管理入口可以保存访问策略。保存后立即限制后续请求，已撤销设备的状态推送会停止。策略单独存入 `VISION/orbit_runtime.local.json.access.json`，重启保留。指定 `ORBIT_CONFIG_FILE` 时在相应配置路径后附加 `.access.json`。该文件损坏时会限制为仅本机。

默认监听 `0.0.0.0:8765`，程序按实际掩码匹配每个连接。只考虑支持的有线和无线物理网卡及其私有 IPv4 网段。找不到合适接口时仅本机可用。网络变化后检测结果最多缓存 30 秒。若曾显式设置 `ORBIT_WEB_HOST` 或 `--host`，启动绑定仍优先。绑定单一局域网地址时，请在服务端电脑上通过该地址管理。需要硬性限制为本机监听时可传 `--host 127.0.0.1`。

**获准的设备无需密码即可查看库存、修改记录和操作外设。** 仅在可信网络使用，避免使用端口转发或反向代理向外开放。IP 名单不验证人员身份。

Windows 下若其他设备无法访问，请确认设备在同一子网且未启用客户端隔离。在管理员 PowerShell 内运行下列命令可为当前工作站的 Python 和网页端口添加入站规则，限专用或域网络的有线和无线本地 IPv4 子网。

```powershell
.\VISION\add_web_gui_firewall_rule_admin.ps1
```

## 入库流程

1. 选择 **入库** 模式。
2. 将物品放到电子秤称盘上，等待重量稳定。
3. 点击拍照，确认主相机和辅助相机画面正常。
4. 调整绿色框选，使其覆盖完整待入库物品。
5. 点击识别。云端模式确认后发送框选裁图、可用测量值和分类候选。整图上下文、辅图及库位默认省略。命令行可用 `--ai-send-context` 和 `--ai-send-locations` 分别启用。
6. 在 GUI 中编辑名称、分类、品牌、型号、数量、重量、尺寸、标签、位置、描述和识别依据。
7. 同名库位按完整路径选择。核对新增分类后提交。出现中断时保留原记录，按进度补做详情或照片。
8. 预览标签，确认内容和二维码尺寸。
9. 隔离单张 RFID 标签，核对物品、编号、原 EPC 和新 EPC，再确认打印或写签。
10. 写入完成后可点击清除，进入下一个物品。

## 找物流程

1. 选择 **找物** 模式。
2. 用名称、编号、品牌、型号、位置或标签搜索 Homebox 物品。
3. 左侧结果区可在 **Homebox** 和 **RFID** 两个标签页之间切换；两边状态相互独立。
4. 使用 RFID 盘点读取天线附近 EPC，并尝试匹配 Homebox 中的 O.R.B.I.T. 编号。
5. 打开匹配物品后，可查看位置、标签、编号和 Homebox 链接。
6. 点击 **搜索 RFID** 可持续刷新目标标签的 RSSI、天线和更新时间；停止搜索或切换物品后轮询自动结束。

RFID 盘点结果按已匹配物品优先、RSSI 强度优先排序；未匹配标签会保留 EPC、RSSI 和天线信息，方便判断附近是否有未登记或旧规范标签。

盘点会区分未登记、重复码、无效编号、库存未查全和服务不可用。无法核实唯一绑定时不追踪，切换目标后旧请求的结果会被忽略。

## Homebox 约定

- `name`：人能快速理解的物品名称。
- `manufacturer`：制造商或品牌，例如 `Canon`、`HIKVISION`、`Guanglu`。
- `modelNumber`：真实型号或规格，不要把品牌重复写入型号。
- `tags`：作为性质分类使用，优先逐字严格复用 Homebox 已有标签。
- `suggested_location`：优先逐字严格复用 Homebox 已有位置；不存在时需确认创建。
- `weight` 采用有效秤值或人工确认值，可清空。
- `measured_size` 采用可靠深度估算或人工确认的尺寸，原始结果另存。
- `notes`：保存 AI 推理依据、入库时间、尺寸和识别上下文。

`General`、`AI识别`、`O.R.B.I.T.` 等系统或测试来源标签不应作为正式业务分类标签。

## 标签、RFID 和资产编号

新入库物品使用 10 位纯数字资产码作为底层编号：

```text
YYMMDDNNNN
```

例如 `2607060001` 表示 `2026-07-06` 当天第 `0001` 个入库物品。

- Homebox `assetId`：写入纯数字资产码，例如 `2607060001`。
- RFID EPC：写入同一个纯数字资产码的 ASCII 字节，例如 `2607060001`。
- GUI/PET 显示码：在纯数字资产码前加显示前缀，例如 `ORB-2607060001`。
- GUI 的“资产编号”编辑框只填写纯数字资产码，不填写 `ORB-` 显示前缀。
- Homebox 可能会把 `assetId` 自动格式化显示，例如 `2607060001` 显示为 `260-7060001`；读取和匹配时 O.R.B.I.T. 会还原为纯数字规范码。

这样 `ORB-` 只作为人读显示前缀，不占用 RFID EPC 字节；RFID 与 Homebox 仍保持同一个可互相推导的底层编号。

- 人读 PET 标签：物品名、品牌/型号、重量、尺寸、分类标签、位置和显示码。
- AR/QR PET 标签：所有者姓名与电话、物品名、显示码、ArUco 定位标记和 Homebox 物品页二维码。标记可能重复，身份以完整编号和物品 ID 为准。
- RFID 标签：写入 96-bit EPC 范围内的纯数字资产码，默认 10 bytes / 80 bits。

二维码当前只写入 Homebox 物品页 URL：

```text
http://<homebox-host>/item/<item-id>
```

正式写签要求十位有效编号与物品 ID 在当前 Homebox 实例唯一对应。缺失、重复、截断或无法核对时停止。旧 EPC 属于另一物品时禁止覆盖。隔离实物仍需人工确认，多个实体可能带相同的 EPC。

写入前后分别连续盘点。原 EPC 与新 EPC 相同只补验，不重复写入。回读不明确时先核对原标签。打印结果仅代表送入队列，请检查实际出纸后再决定是否补印。

## 入库记录

GUI 会在以下时机保存 `.orbit-intake.json`：

- Homebox 入库成功后。
- 打印入队、写签、部分成功或中断后。
- 用户手动保存当前入库状态时。

记录文件包含 GUI 可恢复状态、Homebox 物品摘要、标签/RFID 写入结果和相关运行时文件索引。格式包含 `schema`、`schema_version`、`min_reader_schema_version`，用于后续版本兼容。

默认保存目录：

```text
VISION/intake_records/
```

该目录默认在 `.gitignore` 中排除，因为记录中可能包含内网 Homebox URL、物品信息、图片路径和本地硬件状态。

在网页中点「导入记录」可选择存档，或从同一工作站的 `VISION/logs/` 中选择已识别的 `orbit_scan_*.json`。保留本机 `VISION/intake_records/homebox.sqlite3` 和原图。创建或上传结果未知时先核对 Homebox，避免把同一实物重新拍成下一件。

## 常用命令

系统诊断：

```powershell
python .\VISION\main.py diagnose
```

读取电子秤：

```powershell
python .\VISION\main.py scale --scale-port COM9
```

读取 RFID：

```powershell
python .\VISION\main.py rfid-read --rfid-port COM3
```

写入 RFID EPC：

```powershell
python .\VISION\main.py rfid-write --rfid-port COM3 --epc-hex 32363037303630303031 --target-epc <原EPC十六进制> --item-id <Homebox物品ID>
```

拍摄主相机图像：

```powershell
python .\VISION\main.py capture
```

启动完整监听流程：

```powershell
python .\VISION\main.py run
```

已预留编号的操作可使用原始采集结果文件名续作。执行前请把示例中的占位符换成实际值。

```powershell
python .\VISION\main.py resume-intake --result-name orbit_scan_<采集ID>.json
```

## 离线回归测试

在仓库根目录、已激活的工作站 Conda 环境中运行以下命令。前端测试使用 Node.js 22 或更高版本，无需安装 npm 包。

```powershell
python -B -X utf8 -m unittest discover -s tests -v
node --check VISION/web/app.js
node --test tests/test_web.cjs
```

仅做离线开发时，可在单独的 Python 3.11 环境中安装 `python -m pip install -r tests/requirements.txt`。该文件使用无界面版 OpenCV，避免与工作站的 OpenCV 混装。

## 隐私和开源注意事项

仓库默认排除以下本地数据：

- `.env`、`.env.*`
- `VISION/logs/`
- `VISION/intake_records/`
- 图片文件 `*.jpg`、`*.jpeg`、`*.png`、`*.bmp`
- 本地驱动包 `VISION/drivers/`

提交前仍建议扫描一遍：

```powershell
rg -n "HOMEBOX_PASSWORD|HOMEBOX_TOKEN|password|token|secret" .
```

## 已知限制

- 编号预留保护共享同一操作记录的单工作站。多工作站同时建档需要服务端统一分配或唯一约束。
- D435i 深度分割对黑色、透明、反光和复杂背景物体不稳定，仍需要人工框选确认。
- RealSense 硬件 ROI 曝光在部分设备组合上可能返回 `Invalid parameter`，当前主要使用软件曝光补偿和图像增强。
- 本机 4GB 显存运行视觉语言模型速度有限，正式入库建议使用局域网高显存 GPU 主机上的 Ollama 或 OpenAI 兼容云端模型。
- 视觉模型可能混淆品牌、规格和型号，入库前必须人工确认。
- RFID 当前主要写 EPC 区，不锁卡、不写 User 区。
- 找物模式仍处于早期阶段，RFID RSSI 可用于近距离信号搜索，但尚未完成方向估计和 3D/Unity 数字孪生。

## 路线图

- 改进纯视觉或远程 SAM 类分割，减少对深度分割的依赖。
- 完善找物模式：位置树、RFID RSSI 趋势可视化、批量盘点和物品详情页。
- 增加标签模板编辑器，支持不同纸张和不同信息密度。
- 支持 RFID User 区写入、重复写保护和更完整的写入校验。
- 将 Homebox 位置树、物品照片和 3DGS/Unity 场景关联，形成可检索的数字孪生。
