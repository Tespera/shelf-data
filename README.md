# shelf

[are.ink](https://are.ink/) 的书影记录数据。每天从[豆瓣主页](https://www.douban.com/people/162368243/)同步一次。

只收录豆瓣上**非私密**的标记。某条改为私密后，下次同步会从数据中移除，但仍留在本仓库的提交历史里。

本仓库只提供数据和封面，页面呈现在博客主题里做。

| 文件 | 内容 |
|---|---|
| `data.json` | 看过、在看；读过、在读、想读，按标记日期倒序 |
| `covers/` | 封面（原尺寸 webp） |
| `scripts/fetch.py` | 抓取脚本 |
| `heartbeat.json` | 每月更新一次，避免定时任务因仓库长期无提交被停用 |

线上地址：`https://are.ink/shelf-data/data.json`，封面为 `https://are.ink/shelf-data/<cover>`。页面在 [are.ink/shelf](https://are.ink/shelf/)。

## data.json 字段

`items[]`：`id`、`source`（douban）、`kind`（movie / tv / book）、`status`（done 看过读过 / doing 在看在读 / wish 想读）、`title`、`year`、`meta`（地区、类型、主创的一行摘要）、`genres`、`marked_at`、`my_rating`（1–5，0 为未评分）、`my_comment`、`my_tags`、`douban_rating`、`url`、`cover`、`cover_w`、`cover_h`；书另有 `spine`、`ink`（书脊底色与字色，从封面取色）。

书还有按真实尺寸摆书架用的出版信息（缺失时页面用常见值代替）：`isbn`；`pages`（每册页数的数组，多册书如“3册(412;420;419页)”有几册就几项）；`height_cm`（高度）；`binding`（精装 / 平装）。书号、页数、装帧来自豆瓣；高度和分册页数来自[国家图书馆书目](http://opac.nlc.cn/)，以它为准。国家图书馆的检索服务经常断开连接，查不到的书每次同步补查一次（每次最多 10 本），查到后不再请求。

## 手动同步

```bash
uv run scripts/fetch.py            # 本地
gh workflow run sync.yml -f probe=true
```
