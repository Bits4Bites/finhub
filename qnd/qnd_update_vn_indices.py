# Run with the following command from the parent company:
# $ python -m qnd.qnd_update_vn_indices

import asyncio
import json
from datetime import datetime

from vfinance import indices as vf_index_service
from vfinance import stocks as vf_stock_service


async def update_vn_index(index: str):
    members = await vf_index_service.get_index_members(index) or []
    members_info = await vf_stock_service.get_info_multi(members, include_exchange_prefix=True, batch_size=30)
    data_obj = []
    for ticker, info in members_info.items():
        data_obj.append(
            {
                "symbol": ticker,
                "company": info.name,
                "sector": info.sector,
                "industry_group": info.industry_group,
            }
        )
    timestamp = datetime.now().strftime("%Y-%m-%d")
    final_obj = {
        "date": timestamp,
        "data": data_obj,
    }
    to_file = f"resources/indices/{index.lower()}.json"
    with open(to_file, "w", encoding="utf-8") as f:
        json.dump(final_obj, f, indent=4, ensure_ascii=False)
    print(f"{index} data with {len(data_obj)} rows has been updated and saved to {to_file}.")


async def main():
    await update_vn_index("VN30")
    await update_vn_index("VN100")
    await update_vn_index("HNX30")


asyncio.run(main())
