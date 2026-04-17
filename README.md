# Wayfair Kitchen & Dining Chairs

这个项目当前的主流程是：

1. 解析已经保存到本地的列表页 HTML。
2. 从列表结果里拿到每个商品的 `product_url`。
3. 直接访问详情页，单次流程内同时抓取：
   - 产品详情字段
   - 近 6 个月评论数
   - review GraphQL 相关缓存信息
4. 输出明细结果和合并结果。

`notebook` 现在更适合做查看、抽样检查和小规模试跑，不建议作为正式总控入口。正式跑数建议使用终端脚本。

## 产物

- `output/kitchen_dining_chairs_list_result.csv`
  - 列表页解析结果，包含 `product_url`，是详情抓取的直接输入。
Batch detail crawl with Feishu notifications every 20 products and a 20 minute gap between batches:



- `output/detail/kitchen_dining_chairs_detail_result.csv`
  - 详情页抓取结果，包含 `detail_*` 字段、`review_node_id`、`recent_review_count_6m` 等。
- `output/kitchen_dining_chairs_merged_result.csv`
  - 列表字段和详情字段合并后的结果表。
- `output/kitchen_dining_chairs_merged_result.xlsx`
  - 可选导出的 Excel 结果表。
- `output/kitchen_dining_chairs_merged_result_images/`
  - 可选的图片输出目录。
- `output/detail/review_node_cache.json`
  - review `nodeId` 缓存。建议保留，补跑时会快很多。

## 环境准备

```powershell
pip install -r requirements.txt
playwright install chromium
```

如果近 6 个月评论数需要通过 Wayfair review GraphQL 请求补齐，还需要准备：

- `txt/wayfair.txt`
  - 从浏览器抓到的 review 请求 cURL 模板，包含必要请求头和 cookie。
- 代理
  - 如果你的网络环境需要代理，可以在命令里传 `--proxy http://127.0.0.1:10809`。

## 推荐流程

### 1. 解析列表页 HTML

把本地列表页 HTML 解析成结构化 CSV：

```powershell
python main.py --input-list-dir html/list_page
```

如果只想测试单个列表页：

```powershell
python main.py --input-list-html html/list_page/list_page1.html
```

这一阶段的核心产物是：

- `output/kitchen_dining_chairs_list_result.csv`

其中最关键的字段是：

- `sku`
- `product_name`
- `product_url`
- `brand`
- `current_price`
- `review_count`

### 2. 直接抓详情页产品信息和近 6 个月评论数

当前推荐用 `run_detail_crawl.py` 作为详情抓取入口。它会基于列表结果里的 `product_url` 直接访问 PDP，并完成：

- 详情字段提取
- review `nodeId` 获取
- 近 6 个月评论数统计
- 明细结果输出

常用命令：

```powershell
python run_detail_crawl.py --input output/kitchen_dining_chairs_list_result.csv --curl-file txt/wayfair.txt --proxy http://127.0.0.1:10809
```

如果只是先小批量试跑：

```powershell
python run_detail_crawl.py --input output/kitchen_dining_chairs_list_result.csv --curl-file txt/wayfair.txt --max-products 5 --proxy http://127.0.0.1:10809
```

如果想固定统计窗口结束日，便于复现同一批数据：

```powershell
python run_detail_crawl.py --input output/kitchen_dining_chairs_list_result.csv --curl-file txt/wayfair.txt --window-end 2026-04-10 --proxy http://127.0.0.1:10809
```

默认会输出：

- `output/detail/kitchen_dining_chairs_detail_result.csv`

### 3. 合并列表结果和详情结果

详情确认没问题之后，再单独运行 `merge_detail_results.py`：

```powershell
python merge_detail_results.py --list-input output/kitchen_dining_chairs_list_result.csv --detail-input output/detail/kitchen_dining_chairs_detail_result.csv
```

默认会输出：

- `output/kitchen_dining_chairs_merged_result.csv`

如果还想额外导出 XLSX：

```powershell
python merge_detail_results.py --list-input output/kitchen_dining_chairs_list_result.csv --detail-input output/detail/kitchen_dining_chairs_detail_result.csv --write-xlsx
```

## 字段说明

详情抓取阶段的关键字段包括：

- `detail_product_name`
- `detail_brand`
- `detail_current_price`
- `detail_rating_value`
- `detail_review_count`
- `detail_material`
- `detail_dimensions`
- `detail_variant_info`
- `review_node_id`
- `review_node_id_source`
- `recent_review_count_6m`
- `recent_review_total_count_api`
- `recent_review_window_start`
- `recent_review_window_end`
- `recent_review_error`
- `detail_error`

合并结果里常用字段包括：

- `sku`
- `product_name`
- `brand`
- `current_price`
- `rating_value`
- `total_review_count`
- `recent_6m_review_count`
- `product_url`

其中：

- `total_review_count`
  - 优先使用详情页或 review 接口拿到的总评论数。
- `recent_6m_review_count`
  - 最近 6 个月评论数，是当前分析里最重要的评论活跃度字段之一。

## 补救和补跑工具

### 单独补跑 recent review

如果你已经有去重后的工作表，想只重跑近 6 个月评论统计，可以使用：

```powershell
python -m crawler.review_recent_6m --input output/merged_result_all_dedup_by_sku.csv --curl-file txt/wayfair.txt --node-cache output/detail/review_node_cache.json --save-node-cache output/detail/review_node_cache.json --resume --proxy http://127.0.0.1:10809
```

这更适合补跑，不是当前推荐的主流程。

### DrissionPage 监听 nodeId

如果普通抓取流程里拿不到 `review_node_id`，可以用 DrissionPage 打开页面并监听 GraphQL 请求：

```powershell
python -m crawler.capture_review_node_ids_drission --input output/merged_result_all_dedup_by_sku.csv --node-cache output/detail/review_node_cache.json --timeout-seconds 30 --scroll-steps 8
```

强制重抓缓存里已有的商品：

```powershell
python -m crawler.capture_review_node_ids_drission --input output/merged_result_all_dedup_by_sku.csv --node-cache output/detail/review_node_cache.json --no-skip-existing
```

### 只重建最终导出表

如果你只是想基于已有工作表重新导出最终 CSV/XLSX：

```powershell
python -m utils.final_result --input output/merged_result_all_dedup_by_sku.csv --output output/merged_result.csv --xlsx-output output/merged_result.xlsx --images-dir output/merged_result_images
```

## 文件约定

- `txt/wayfair.txt`
  - 本地抓包 cURL 模板，建议加入 `.gitignore`。
- `txt/notification.txt`
  - 飞书通知配置，建议加入 `.gitignore`。
- `txt/proxies.txt`
  - 代理列表，建议加入 `.gitignore`。
- `html/`
  - 原始列表页或详情页 HTML。
- `output/`
  - 运行产物目录。
- `output/detail/review_node_cache.json`
  - 可复用缓存，不建议随手删除。

## 当前认知下的主入口

- 列表页解析：`main.py`
- 详情页直爬 + recent review：`run_detail_crawl.py`
- 合并 list + detail：`merge_detail_results.py`
- notebook 控制台：`notebook_control.py`

如果只是正式跑这条链路，优先记这两个命令就够了：

```powershell
python main.py --input-list-dir html/list_page
python run_detail_crawl.py --input output/kitchen_dining_chairs_list_result.csv --curl-file txt/wayfair.txt --proxy http://127.0.0.1:10809
python merge_detail_results.py --list-input output/kitchen_dining_chairs_list_result.csv --detail-input output/detail/kitchen_dining_chairs_detail_result.csv
```
