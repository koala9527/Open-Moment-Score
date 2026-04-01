# Open Moment Score

一个独立、开源、可本地运行的 **FastAPI + SQLite AI 文本打分工作台**。

它适合这类场景：
- 导入一批标题/帖子原始数据
- 配置人工样本
- 接入兼容 OpenAI 协议的大模型（默认适配硅基流动 DeepSeek）
- 按 **100 条一批** 做标题打分
- 在 Web 页面里查看原始数据、处理后数据、任务进度
- 按分数导出 Excel / SQL

## 功能

- SQLite 单文件数据库，结构简化，适合开源和本地部署
- CSV 导入原始数据
- 人工样本管理：单条添加、批量添加、删除
- 大模型配置：`api_key`、`base_url`、`model`、`prompt`、`pass_score`、`batch_size`
- 批量打分：默认每 100 条一批
- 进度展示：总数、已处理、成功、失败、完成状态
- 原始数据列表 / 已处理数据列表
- 相似文本召回：基于 SQLite FTS5 和样本文本做快速检索
- 导出 Excel
- 导出 SQL

## 默认模型配置

- `base_url`: `https://api.siliconflow.cn/v1`
- `model`: `deepseek-ai/DeepSeek-V3`

项目按 **OpenAI 兼容 Chat Completions** 调用接口：
- `POST {base_url}/chat/completions`

## 安装

```bash
cd open_moment_score
python -m venv .venv
# Windows
.venv\Scripts\activate
pip install -r requirements.txt
```

## 运行

```bash
uvicorn main:app --reload --host 127.0.0.1 --port 8099
```

打开：

- `http://127.0.0.1:8099`

## 导入 CSV

Web 页面里直接上传 CSV 即可。

推荐列：
- `moment_id` 或 `id`
- `title`
- `city`
- `city_id`
- `created_at`
- `thumbnail`
- `image_links`

其中只有 `title` 是必需列。

## 导出

- Excel：按分数筛选后导出 `.xlsx`
- SQL：按分数筛选后导出 `INSERT` 语句

## 开源建议

如果你准备公开仓库，建议补充：
- `LICENSE`
- 示例 CSV
- `.env.example`（如果你后续把配置改为环境变量）
- GitHub Actions（格式检查 / 简单测试）
