import pandas as pd

# Detail file
df_detail = pd.read_csv('output/detail/kitchen_dining_chairs_detail_result.csv')
print(f"=== 已完成详情记录 ===")
print(f"总行数: {len(df_detail)}")
if 'product_id' in df_detail.columns:
    print("\n最近3条记录:")
    recent = df_detail[['product_id', 'crawl_time']].tail(3).to_string()
    print(recent)
else:
    print(f"\n列名: {df_detail.columns.tolist()[:10]}")
    print(df_detail.tail(3).to_string())

# List file
df_list = pd.read_csv('output/kitchen_dining_chairs_list_result.csv')
print(f"\n=== 列表总商品 ===")
print(f"总行数: {len(df_list)}")

# Check unique SKUs
if 'product_url' in df_list.columns:
    skus = df_list['product_url'].nunique()
    print(f"唯一SKU数: {skus}")

print(f"\n=== 剩余待爬取 ===")
print(f"约剩: {len(df_list) - len(df_detail)} 个商品")
