import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / sys.argv[1]))
import hashlib
import json
from importlib import import_module

from sites import identity

import collector

for module in ("campaign", "deployment", "recovery"):
    import_module(module)

root = Path(collector.__file__).parent
seal = json.loads(next(root.glob("release*.json")).read_bytes())
for name, digest in seal.items():
    if name.startswith("input/") or name in {"선정근거.csv", "seed_D.json"}:
        continue
    if hashlib.sha256((root / name).read_bytes()).hexdigest() != digest:
        raise ValueError(f"release mismatch: {name}")
cases = {
    "buyKOREA": "buykorea.org/ec/prd/selectGoodsDetail.do?goodsSn=123",
    "tradeKorea": "www.tradekorea.com/product/detail/P123/item",
    "komachine": "www.komachine.com/ko/companies/test/products/123",
    "Daedanhae": "www.bearingt.com/goods/goods_view.php?goodsNo=123",
    "SsangyongTMS": "ssytms.com/product/item/123/",
    "daara": "www.daara.co.kr/sell/s_view.php?no=123",
    "DeviceMart": "www.devicemart.co.kr/goods/view?no=123",
    "GobizKOREA": "www.gobizkorea.com/products/GDS_123",
}
for mall, url in cases.items():
    if identity("https://" + url)[:2] != (mall, "123"):
        raise AssertionError(mall)
    try:
        identity("https://" + url.replace("123", "0"))
    except ValueError:
        pass
    else:
        raise AssertionError(mall)
print("8 valid, 8 invalid passed")
