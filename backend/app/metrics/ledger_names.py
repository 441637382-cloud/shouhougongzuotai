"""档案简称匹配。模糊匹配始终在全部档案内判断唯一性。"""
import re
from functools import lru_cache

# 2026-12-22 按档案名单和工时填报里的客户名逐个看过。None 表示名字像、但不是同一家，不能按包含关系对上。
CUSTOMER_ALIASES = {
    "湘财(运维)": "湘财证券", "民生证券": "国联民生", "有道": "网易有道", "上海质子重离子": "上海质子医院", "国贸-集团": "浙江国贸-集团",
    "陕西省大数据集团": "陕西大数据", "陕西国资平台-陕西省大数据": "陕西大数据", "陕数": "陕西大数据",
    "渊亭": "厦门渊亭", "立华木业": "立华牧业",
    "中金所": None, "互娱": None, "广汽集团": None, "中免集团": None, "上数集团": None,
}


def _short(name):
    name = re.sub(r"\s+|股份|集团|有限公司|公司", "", name)
    return re.sub(r"-?测试$", "", name)


def matcher(profiles, aliases=None):
    names = {name: _short(name) for name in profiles}
    aliases = {**CUSTOMER_ALIASES, **(aliases or {})}

    @lru_cache(maxsize=4096)
    def resolve(raw):
        name = (raw or "").strip()
        clean = re.sub(r"[(（][^()（）]*[)）]", "", name).strip()
        for value in (name, clean):
            if value in names:
                return value
            if value in aliases:
                target = aliases[value]
                return target if target in names else None
        other = _short(clean)
        if not other:
            return None
        exact = [n for n, s in names.items() if s == other]
        if exact:
            return exact[0] if len(exact) == 1 else None
        if len(other) >= 2:
            found = [n for n, s in names.items() if len(s) >= 2 and (s in other or other in s)]
            if len(found) == 1:
                return found[0]
        return None

    return resolve
