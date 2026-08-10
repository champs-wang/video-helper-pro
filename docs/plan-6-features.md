---
AIGC:
    Label: "1"
    ContentProducer: 001191440300708461136T1XGW3
    ProduceID: c10ea8a815cde73020319532f0b83ee1_dddbf7f18b0811f1a093525400287e28
    ReservedCode1: W7+Q6h0aRZ1z5pH1ciin6XfaHuXX0B7XyN0mXNJiVAC93NLgVUTkP810nZ4R/fuQpHa7Du3/LEzogFvDoRncfB9QR+EVV3ItirilAt4Cg3HH4MWMbWoEk370CxnpFlrzOIReOeZIPofPJjNlGIXW01lEkJ+QAFQcainmiTHC9kng5lmYHe/lIFqnU3s=
    ContentPropagator: 001191440300708461136T1XGW3
    PropagateID: c10ea8a815cde73020319532f0b83ee1_dddbf7f18b0811f1a093525400287e28
    ReservedCode2: W7+Q6h0aRZ1z5pH1ciin6XfaHuXX0B7XyN0mXNJiVAC93NLgVUTkP810nZ4R/fuQpHa7Du3/LEzogFvDoRncfB9QR+EVV3ItirilAt4Cg3HH4MWMbWoEk370CxnpFlrzOIReOeZIPofPJjNlGIXW01lEkJ+QAFQcainmiTHC9kng5lmYHe/lIFqnU3s=
---


# Video Helper Pro - 六项功能实现方案

> 日期: 2026-07-29 | 项目: video-helper-pro | 仓库: C:\Users\champ\source\video-helper-pro

---

## 一、总体架构概览

```
┌─────────────────────────────────────────────────┐
│  apps/desktop (Electron)                        │
│  ├─ main.ts        ← 自启动 + 深层链接         │
│  └─ preload.ts     ← IPC 桥接                  │
├─────────────────────────────────────────────────┤
│  apps/web (Next.js 16)                          │
│  ├─ Settings 页面   ← Obsidian 路径 / NAS 配置  │
│  ├─ Project 页面    ← 完整转录 + 时间戳跳转     │
│  └─ URL 参数解析    ← ?url= 自动提交           │
├─────────────────────────────────────────────────┤
│  services/core (FastAPI)                        │
│  ├─ api/settings.py  ← Obsidian/NAS 配置 CRUD   │
│  ├─ api/results.py   ← 完整转录接口             │
│  ├─ pipeline/*       ← 摘要带图+时间戳          │
│  └─ storage/*        ← 多路径存储               │
└─────────────────────────────────────────────────┘
```

现存关键文件:
- Electron 主进程: `apps/desktop/src/main.ts` (739 行)
- 后端设置 API: `services/core/src/core/app/api/settings.py` (1417 行)
- 后端配置: `services/core/src/core/settings.py` (148 行)
- 数据目录: `%APPDATA%/video-helper/data/`

---

## 二、逐项实现方案

### 需求 1: 开机自启动 (默认开启)

**实现层级**: Electron 主进程

**方案**: 使用 Electron 原生 `app.setLoginItemSettings()` API，在 `main.ts` 中添加。

**改动文件**:
- `apps/desktop/src/main.ts` — 添加自启动逻辑
- `apps/desktop/src/preload.ts` — 暴露出 IPC 方法给渲染进程控制开关
- `apps/web` 设置页面 — 添加开关 UI

**具体实现**:

#### 1.1 `main.ts` — 自启动注册 (约 25 行新增)

在 `app.whenReady()` 回调内、`createWindow()` 之后添加:

```typescript
// 开机自启动 (默认开启)
const autoLaunchKey = 'autoLaunchEnabled';

// 首次运行或未设置时，默认开启
const stored = (() => {
  try {
    // 用 electron-store 或直接读写 userData 下的 JSON
    const fs = require('fs');
    const configPath = path.join(app.getPath('userData'), 'config.json');
    if (fs.existsSync(configPath)) {
      return JSON.parse(fs.readFileSync(configPath, 'utf-8'));
    }
  } catch {}
  return {};
})();

const autoLaunchEnabled = stored[autoLaunchKey] !== false; // 默认 true
app.setLoginItemSettings({
  openAtLogin: autoLaunchEnabled,
  path: process.execPath,
  args: ['--hidden'], // 启动后最小化到托盘
});

// IPC: 读写自启动状态
ipcMain.handle('get-auto-launch', () => autoLaunchEnabled);
ipcMain.handle('set-auto-launch', (_event, enabled: boolean) => {
  const fs = require('fs');
  const configPath = path.join(app.getPath('userData'), 'config.json');
  const config = (() => {
    try { return JSON.parse(fs.readFileSync(configPath, 'utf-8')); } catch {}
    return {};
  })();
  config[autoLaunchKey] = enabled;
  fs.writeFileSync(configPath, JSON.stringify(config, null, 2));
  app.setLoginItemSettings({ openAtLogin: enabled, path: process.execPath, args: ['--hidden'] });
  return enabled;
});
```

#### 1.2 `preload.ts` — IPC 暴露

```typescript
contextBridge.exposeInMainWorld('electronAPI', {
  // ... existing ...
  getAutoLaunch: () => ipcRenderer.invoke('get-auto-launch'),
  setAutoLaunch: (enabled: boolean) => ipcRenderer.invoke('set-auto-launch', enabled),
});
```

#### 1.3 前端设置页面

在 Settings 页面的"通用"区域添加一个 Switch 开关:
- 标签: "开机自动启动"
- 默认状态: 开启
- 调用 `window.electronAPI.setAutoLaunch(true/false)`

---

### 需求 2: URL 参数传递视频链接

**实现层级**: Next.js 前端

**方案**: 在首页/项目页解析 `?url=` 查询参数，自动填充视频链接输入框并触发表单提交。

**改动文件**:
- `apps/web/src/app/page.tsx` (或首页组件)
- `apps/web/src/app/projects/page.tsx` (如果项目页有新建入口)

**具体实现**:

```typescript
// 在首页组件的 useEffect 中
useEffect(() => {
  const params = new URLSearchParams(window.location.search);
  const videoUrl = params.get('url') || params.get('video');
  if (videoUrl) {
    // 自动填充并提交
    setVideoUrl(videoUrl);
    // 可选: 自动触发处理
    router.push(`/projects/new?url=${encodeURIComponent(videoUrl)}`);
  }
}, []);
```

**使用示例**:
- `http://localhost:3000/?url=https://www.bilibili.com/video/BV1xx411c7mD`
- `http://localhost:3000/?url=https://www.youtube.com/watch?v=dQw4w9WgXcQ`

**扩展**: 如果需要从外部应用通过命令行打开，在 `Electron main.ts` 中注册深层链接协议:

```typescript
// 注册 video-helper:// 协议
if (process.defaultApp) {
  if (process.argv.length >= 2) {
    app.setAsDefaultProtocolClient('video-helper', process.execPath, [path.resolve(process.argv[1])]);
  }
} else {
  app.setAsDefaultProtocolClient('video-helper');
}

// 处理协议链接
app.on('open-url', (event, url) => {
  // video-helper://analyze?url=xxx
  const parsed = new URL(url);
  const videoUrl = parsed.searchParams.get('url');
  if (videoUrl && mainWindow) {
    mainWindow.loadURL(`http://127.0.0.1:3000/?url=${encodeURIComponent(videoUrl)}`);
  }
});
```

---

### 需求 3: 完整转录文本 + 时间戳跳转

**实现层级**: 后端 Pipeline + 前端展示

**核心改造点**:
1. 后端确保转录阶段产出完整的逐句时间戳数据
2. 后端 API 返回完整转录 JSON (每句含 start/end/text)
3. 前端渲染完整转录列表，点击时间戳跳转视频

**改动文件**:
- `services/core/src/core/pipeline/` — 转录阶段
- `services/core/src/core/app/api/results.py` — 新增完整转录接口
- `apps/web` 项目详情页 — 渲染完整转录

**具体实现**:

#### 3.1 后端数据结构

TranscriptSegment 的 JSON 格式:

```json
{
  "transcript": [
    {
      "index": 0,
      "start": 0.0,
      "end": 3.5,
      "text": "大家好，今天我们来讨论..."
    },
    {
      "index": 1,
      "start": 3.5,
      "end": 7.2,
      "text": "人工智能在医疗领域的应用..."
    }
  ],
  "language": "zh",
  "duration": 3600.0
}
```

#### 3.2 后端 API 新增

在 `results.py` 中新增:

```python
@router.get("/projects/{project_id}/transcript/full")
def get_full_transcript(project_id: str, session: Session = Depends(get_db_session)):
    """返回完整转录文本，包含时间戳"""
    # 从 pipeline 结果中取出 transcript 字段
    # 如果 ASR 阶段没有保存完整转录，需要修改 pipeline 保存逻辑
    ...
```

#### 3.3 前端渲染

在项目详情页新增"完整转录"标签页:
- 使用虚拟滚动 (react-window / @tanstack/virtual) 渲染长列表
- 每行显示: `[MM:SS] 文本内容`
- 时间戳可点击，调用 `videoRef.current.currentTime = start`
- 当前播放位置高亮当前句子

```tsx
function TranscriptLine({ segment, isActive, onSeek }) {
  return (
    <div className={`transcript-line ${isActive ? 'bg-primary/10' : ''}`}>
      <button
        className="timestamp text-sm text-primary font-mono cursor-pointer hover:underline"
        onClick={() => onSeek(segment.start)}
      >
        {formatTimestamp(segment.start)}
      </button>
      <span className="text ml-2">{segment.text}</span>
    </div>
  );
}
```

---

### 需求 4: Obsidian 仓库集成

**实现层级**: 后端设置 + 导出服务

**方案**: 设置页面配置 Obsidian Vault 路径，分析完成后自动将 Markdown 笔记 + 转录文本导出到该路径下的独立项目目录。

**改动文件**:
- `services/core/src/core/app/api/settings.py` — Obsidian 路径 CRUD
- `services/core/src/core/db/` — 新增 migration
- `services/core/src/core/services/obsidian_exporter.py` — 新文件，导出服务
- `services/core/src/core/pipeline/` — pipeline 完成后触发导出
- `apps/web` 设置页面 — 路径选择 UI

**具体实现**:

#### 4.1 后端数据模型

在 settings 表或新的配置表中存储:

```python
# obsidian_vault_path: str | None  (例如 D:\Obsidian\MyVault)
```

Migration SQL:
```sql
-- 新增 obsidian 配置列或独立表
ALTER TABLE settings ADD COLUMN obsidian_vault_path TEXT;
```

建议在现有 `settings.json` 机制或 SQLite 的 key-value 表中存储。

#### 4.2 API 接口

```python
# GET  /api/v1/settings/obsidian  → { vaultPath: string | null }
# PUT  /api/v1/settings/obsidian  → Body: { vaultPath: string }

@router.put("/settings/obsidian")
def set_obsidian_vault(body: ObsidianVaultDTO, session: Session = Depends(get_db_session)):
    path_str = (body.vaultPath or "").strip()
    if path_str and not os.path.isdir(path_str):
        raise HTTPException(400, "目录不存在")
    # 持久化到 DB
    ...

@router.get("/settings/obsidian")
def get_obsidian_vault(session: Session = Depends(get_db_session)):
    ...
```

#### 4.3 导出服务 `obsidian_exporter.py`

```python
def export_to_obsidian(project_id: str, vault_path: str):
    """
    将视频分析结果导出到 Obsidian Vault。
    目录结构:
      {vault_path}/
        Video Helper/
          {项目名称}/
            transcript.md    # 完整转录 + 时间戳
            summary.md       # AI 摘要 + 思维导图
            quiz.md          # 测验题目
            assets/          # 关键帧截图
    """
```

生成的 Markdown 示例 (`transcript.md`):

```markdown
# 视频标题 - 完整转录

**来源**: [YouTube](https://youtube.com/watch?v=xxx)
**时长**: 1:05:32
**语言**: zh

---

## 转录文本

- [00:00:00](video-helper://jump/xxx?t=0) 大家好，今天我们来讨论...
- [00:00:03](video-helper://jump/xxx?t=3) 人工智能在医疗领域的应用正在快速发展...
```

#### 4.4 Pipeline 集成

在 Pipeline 完成后，检查 obsidian_vault_path 是否存在，存在则自动调用 `export_to_obsidian`。

#### 4.5 前端设置 UI

- 设置页面新增"Obsidian"区块
- 输入框 + "浏览"按钮 (通过 Electron dialog 选择目录)
- 使用 `window.electronAPI.selectDirectory()` 调用主进程的文件选择对话框

---

### 需求 5: NAS / 网盘存储支持

**实现层级**: 后端存储抽象 + 设置 UI

**方案**: 允许用户配置视频文件存储路径。可设为本地路径或 NAS 映射路径。时间戳跳转通过直接读取视频文件实现，与存储位置无关。

**改动文件**:
- `services/core/src/core/settings.py` — 新增配置项
- `services/core/src/core/storage/` — 存储路径解析
- `services/core/src/core/app/api/settings.py` — 存储配置 API
- `apps/web` 设置页面 — 存储路径配置 UI

**具体实现**:

#### 5.1 配置项

```python
# 视频存储路径 (默认 DATA_DIR/videos)
VIDEO_STORAGE_PATH: str | None = None

# 大文件阈值 (MB)，超过此大小提示使用 NAS
LARGE_VIDEO_THRESHOLD_MB: int = 500
```

#### 5.2 存储路径解析

```python
def resolve_video_storage_path(session: Session) -> Path:
    """
    解析视频存储路径:
    1. 优先使用用户配置的路径
    2. 否则使用默认 DATA_DIR/videos
    """
    custom = get_setting(session, "video_storage_path")
    if custom and os.path.isdir(custom):
        return Path(custom)
    return Path(get_data_dir()) / "videos"
```

#### 5.3 API

```python
@router.put("/settings/storage")
def set_storage_config(body: StorageConfigDTO):
    ...
    # 验证路径可写
    # 持久化
    ...

@router.get("/settings/storage")
def get_storage_config():
    # 返回当前存储路径 + 可用空间
    ...
```

#### 5.4 前端

- 设置页面"存储"区块
- 路径选择器 + 磁盘空间显示
- 大文件阈值滑块 (100MB ~ 10GB)
- 提示: "建议将大视频存储在 NAS 或外接硬盘上以节省本地空间"

---

### 需求 6: AI 摘要配图 + 时间戳

**实现层级**: 后端 Pipeline + 前端展示

**方案**: AI Pipeline 在生成摘要时，附加对应时间点的关键帧截图 URL。前端渲染时，每段摘要配对应截图，点击可跳转。

**改动文件**:
- `services/core/src/core/pipeline/` — 关键帧提取 + LLM prompt 调整
- `services/core/src/core/app/api/results.py` — 返回带图摘要
- `apps/web` 项目详情页 — 渲染带图摘要

**具体实现**:

#### 6.1 关键帧提取 (已有基础)

项目已集成 FFmpeg + LLM 辅助关键帧提取 (`docs/assets/core-flow.png` 所示)。需要确保:

```python
# pipeline 中提取关键帧
keyframes = extract_keyframes(video_path, timestamps=[
    # 每个 AI 摘要段对应的时间区间
    {"start": 120.0, "end": 180.0, "topic": "医疗AI应用"},
    ...
])
# 对每个区间取中间帧或场景变化最大的帧
```

#### 6.2 LLM Prompt 调整

在 MapReduce 分析阶段，prompt 要求 LLM 为每个知识要点返回时间戳区间:

```
请分析以下视频片段，对每个知识要点提供:
1. 要点标题
2. 简要解释 (2-3 句)
3. 时间区间 (start_sec, end_sec)

格式:
{
  "insights": [
    {"title": "...", "content": "...", "start": 120, "end": 180},
    ...
  ]
}
```

#### 6.3 结果数据结构

```json
{
  "insights": [
    {
      "id": "insight_1",
      "title": "医疗AI的三个应用方向",
      "content": "医疗AI目前主要集中在影像诊断、药物发现和临床决策支持三个方向...",
      "start": 120.5,
      "end": 185.2,
      "keyframe_url": "/api/v1/assets/keyframes/proj_xxx/frame_120_0.jpg"
    }
  ]
}
```

#### 6.4 前端渲染

在项目详情页的"AI 摘要"区域，每张卡片包含:
- 关键帧缩略图 (左侧或顶部)
- 要点标题 + 内容
- 时间戳链接 `[02:00 - 03:05]`，点击跳转

```tsx
function InsightCard({ insight, onSeek }) {
  return (
    <div className="insight-card flex gap-4 p-4 border rounded-lg">
      <img
        src={insight.keyframe_url}
        className="w-40 h-24 object-cover rounded cursor-pointer"
        onClick={() => onSeek(insight.start)}
      />
      <div>
        <h4 className="font-semibold">{insight.title}</h4>
        <p className="text-sm text-muted-foreground mt-1">{insight.content}</p>
        <button
          className="text-xs text-primary mt-2 hover:underline"
          onClick={() => onSeek(insight.start)}
        >
          [{formatTime(insight.start)} - {formatTime(insight.end)}]
        </button>
      </div>
    </div>
  );
}
```

---

## 三、数据库变更汇总

需要新增的 Migration:

| Migration | 内容 |
|-----------|------|
| `add_obsidian_settings` | 新增 `obsidian_vault_path` 配置 |
| `add_storage_settings` | 新增 `video_storage_path` / `large_video_threshold_mb` |
| `add_full_transcript` | 确保 pipeline 结果表有完整 transcript JSON 字段 |
| `add_keyframe_mapping` | insights 与 keyframes 的关联表 |

---

## 四、前端路由与页面

| 路由 | 变更 |
|------|------|
| `/settings` | 新增: 自启动开关、Obsidian 路径、存储路径 |
| `/projects/[id]` | 新增: 完整转录标签页、带图摘要卡片 |
| `/` (首页) | 新增: `?url=` 参数解析 |

---

## 五、实施顺序建议

按依赖关系和难度排序:

1. **需求 2** (URL 参数) — 最独立，纯前端，1 天
2. **需求 1** (自启动) — 依赖 Electron，独立，1 天
3. **需求 3** (完整转录+时间戳) — 核心功能，后端+前端，2-3 天
4. **需求 4** (Obsidian 集成) — 依赖 3 的转录数据，3 天
5. **需求 6** (摘要配图+时间戳) — 依赖 3 和现有 pipeline，2-3 天
6. **需求 5** (NAS 存储) — 最复杂，需测试网络路径，3-4 天

**总计预估**: 12-15 个工作日

---

## 六、风险与注意事项

1. **NAS 路径校验**: Windows 网络路径 (如 `\\192.168.1.100\videos`) 需要额外处理权限和可用性检测
2. **Obsidian 并发写入**: 如果用户同时在 Obsidian 中编辑导出的文件，需注意文件锁定
3. **完整转录性能**: 1 小时视频的逐句转录可能上千行，前端必须使用虚拟滚动
4. **关键帧存储**: 每个视频可能产生数十张关键帧，需考虑存储空间
5. **向后兼容**: 所有新字段都应有默认值，不影响已有数据分析结果
*（内容由AI生成，仅供参考）*
