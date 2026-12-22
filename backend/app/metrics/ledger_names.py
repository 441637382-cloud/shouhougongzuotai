"""档案简称匹配。模糊匹配始终在全部档案内判断唯一性。"""
import re
from functools import lru_cache

CUSTOMER_ALIASES = {"湘财(运维)": "湘财证券", "中金所": None}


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
