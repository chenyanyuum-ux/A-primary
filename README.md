# A 股实时选股筛选器

这是一个可部署的 Flask 网页应用。前端页面调用后端 API 获取 A 股行情，后端通过 AkShare/Sina 抓取实时快照，并用 BaoStock 补充行业分类。

## 本地运行

```bash
python3 -m pip install -r requirements.txt
python3 app.py
```

打开：

```text
http://127.0.0.1:5050
```

## API

- `GET /api/stocks`：返回缓存内的最新行情。默认缓存 300 秒。
- `POST /api/refresh`：强制刷新行情。
- `GET /healthz`：健康检查。

## 部署

Render、Railway、Fly.io 等 Python Web 服务都可以部署。

推荐配置：

```text
Build command: pip install -r requirements.txt
Start command: gunicorn app:app --bind 0.0.0.0:$PORT --timeout 180
```

可选环境变量：

```text
CACHE_TTL_SECONDS=300
INDUSTRY_CACHE_TTL_SECONDS=86400
```

## 注意

公开行情接口可能限流或短暂不可用。应用会使用本地缓存兜底；如果部署平台的出口网络无法访问新浪/BaoStock，刷新接口会失败。

该工具仅用于研究和筛选，不构成投资建议。
