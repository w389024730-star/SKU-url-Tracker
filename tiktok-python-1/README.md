# Social Media Post Tracker (TikTok / YouTube / Facebook / Instagram)
# 社媒帖子追踪台（TikTok / YouTube / Facebook / Instagram）

Local learning workspace for extracting public post data, tracking TikTok trends, and managing brand/SKU-level collections in one UI.
本项目是一个本地学习工具，用于抓取公开社媒帖子数据、追踪 TikTok 趋势，并在统一界面中按品牌/SKU 管理数据。

## Features | 功能

1. Multi-platform extraction: TikTok, YouTube, Facebook, Instagram.
1. 多平台抓取：TikTok、YouTube、Facebook、Instagram。
2. Sidebar workspace with `Home` and `Brands`.
2. 侧边栏工作台：`首页` + `品牌` 两级入口。
3. Built-in brands: `mibro` and `70mai`.
3. 内置品牌：`mibro` 和 `70mai`。
4. Add SKU modules under each brand.
4. 每个品牌下可添加多个 SKU 模块。
5. Auto-detect platform from mixed URLs (`fb/tt/ytb/ins`).
5. 可对混合链接自动识别平台（`fb/tt/ytb/ins`）。
6. Real-time incremental rendering while processing multiple links.
6. 多链接抓取时支持实时回填（先出结果先显示，未完成显示“抓取中”）。
7. Force refresh support to fetch latest data.
7. 支持强制刷新抓取最新数据。
8. Group records by platform within each SKU.
8. 同一 SKU 内按平台自动分组展示。
9. History export to CSV via API.
9. 支持通过 API 导出历史 CSV。
10. Home demo area for single-link extraction preview (with cover image).
10. 首页演示区支持单链接抓取预览（含封面图）。
11. TikTok demo fields include account name/id, followers, posts, view rate, and engagement rate.
11. TikTok 演示区新增账号名称/ID、粉丝数、发帖数、观看率、互动率。
12. Facebook extractor can enrich more public fields (when available), including published time, comments, and shares.
12. Facebook 抓取在可用时会补充更多公开字段（如发布时间、评论、分享）。

## Quick Start | 快速启动

### Windows (PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
python -m playwright install chromium
uvicorn app.main:app --reload --port 8000
```

Open / 打开: `http://127.0.0.1:8000`

## Deploy on Render | 部署到 Render

This repo now includes `Dockerfile` and `render.yaml` for Render.
仓库已包含 `Dockerfile` 与 `render.yaml`，可直接用于 Render。

### Steps | 步骤

1. Push this project to GitHub.
1. 先把项目推送到 GitHub。
2. In Render, click `New +` -> `Blueprint`, and select this repo.
2. 在 Render 里点击 `New +` -> `Blueprint`，选择该仓库。
3. Confirm service settings from `render.yaml` and deploy.
3. 确认 `render.yaml` 里的服务配置后直接部署。
4. After build is done, open `https://<your-service>.onrender.com/health`.
4. 构建完成后访问 `https://<你的服务>.onrender.com/health` 检查状态。

### Important notes | 重要说明

1. Free web services can sleep when idle, so scheduled track jobs may pause while sleeping.
1. 免费实例空闲会休眠，休眠期间定时追踪任务会暂停。
2. `DATA_DIR` defaults to `/var/data` in Render config. On free instances, local disk is not persistent across instance replacement.
2. Render 配置里 `DATA_DIR=/var/data`。免费实例不提供持久磁盘，实例替换后本地数据可能丢失。
3. For stable long-running tracking + persistent history, use a paid instance and persistent disk.
3. 如果要稳定跑长期追踪并保留历史，建议升级到付费实例并挂载持久磁盘。

## UI Workflow | 页面使用流程

1. Go to `Brands` in the sidebar.
1. 在侧边栏进入 `品牌`。
2. Select `mibro` or `70mai`.
2. 选择 `mibro` 或 `70mai`。
3. Click `添加 SKU` to create a module.
3. 点击 `添加 SKU` 创建模块。
4. Paste multiple URLs (one per line).
4. 粘贴帖子链接（每行一条）。
5. Click `自动识别并抓取` or `刷新最新数据`.
5. 点击 `自动识别并抓取` 或 `刷新最新数据`。
6. Check grouped results under TikTok/YouTube/Facebook/Instagram.
6. 在 TikTok/YouTube/Facebook/Instagram 分组下查看结果。

### Home Demo Workflow | 首页演示区流程

1. Go to `Home`.
1. 进入 `首页`。
2. Scroll to `抓取演示区`.
2. 滚动到 `抓取演示区`。
3. Paste one link, and choose TikTok region if needed.
3. 粘贴单条链接；若为 TikTok 可选择区域。
4. Click `演示抓取`.
4. 点击 `演示抓取`。
5. Review extracted fields, cover image, and request ID.
5. 查看返回字段、封面图与请求 ID。

## API Overview | 接口总览

### Common

1. `GET /`
2. `GET /health`
3. `GET /api/image-proxy?url=...`

### TikTok

1. `POST /api/tiktok/extract`
2. `POST /api/tiktok/extract-batch`
3. `GET /api/tiktok/history?limit=30`
4. `GET /api/tiktok/history.csv?limit=500`
5. `POST /api/tiktok/tracks`
6. `GET /api/tiktok/tracks?limit=100`
7. `POST /api/tiktok/tracks/{job_id}/run-now`
8. `POST /api/tiktok/tracks/{job_id}/stop`
9. `GET /api/tiktok/tracks/{job_id}/trend?limit=400`

### YouTube

1. `POST /api/youtube/extract`
2. `POST /api/youtube/extract-batch`
3. `GET /api/youtube/history?limit=20`
4. `GET /api/youtube/history.csv?limit=500`

### Facebook

1. `POST /api/facebook/extract`
2. `POST /api/facebook/extract-batch`
3. `GET /api/facebook/history?limit=20`
4. `GET /api/facebook/history.csv?limit=500`

### Instagram

1. `POST /api/instagram/extract`
2. `POST /api/instagram/extract-batch`
3. `GET /api/instagram/history?limit=20`
4. `GET /api/instagram/history.csv?limit=500`

## Request Examples | 请求示例

### TikTok single extract | TikTok 单条抓取

`POST /api/tiktok/extract`

```json
{
  "url": "https://vt.tiktok.com/xxxxxx/",
  "region": "TH",
  "force_refresh": false
}
```

### Facebook batch extract | Facebook 批量抓取

`POST /api/facebook/extract-batch`

```json
{
  "urls": [
    "https://www.facebook.com/reel/xxxxxxxxxxxx/",
    "https://www.facebook.com/share/r/xxxxxxxxxx/"
  ],
  "force_refresh": true
}
```

## Notes | 说明

1. This project only targets publicly available page data.
1. 本项目仅用于抓取公开可访问页面的数据。
2. Some Facebook share links (`/share/r/...`) may not expose full fields.
2. 部分 Facebook 分享短链（`/share/r/...`）可能无法返回完整字段。
3. TikTok links may fail intermittently due to region/network/risk checks.
3. TikTok 链接可能因区域、网络或风控出现间歇失败。
4. The web UI stores workspace state in browser localStorage.
4. 前端工作台状态保存在浏览器 localStorage 中。
5. In Home demo, TikTok `view rate = views / followers`, `engagement rate = (likes+comments+shares+favorites) / views`.
5. 首页演示区中，TikTok `观看率 = 播放 / 粉丝`，`互动率 = (点赞+评论+分享+收藏) / 播放`。
6. Facebook public pages may not always expose all fields; missing values are normal when source page does not provide them.
6. Facebook 公开页面不一定总是暴露全部字段；源页面无该字段时返回缺失值属于正常情况。

## Disclaimer | 免责声明

For learning/research only. Follow each platform's terms and local laws before collecting and using data.
仅供学习和研究用途。请在抓取与使用数据前遵守平台条款与当地法律法规。
