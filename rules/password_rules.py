"""密码候选的基础规则。"""

import re

# 数字越小，表示候选密码的尝试优先级越高。
PASSWORD_PRIORITY = {
    "empty_folder_name": 1,
    "folder_name_part": 2,
}

_EMPTY_FOLDER_PREFIX = re.compile(
    r"^(?:解压缩密码|解压密码|解压码|提取码|密码|口令|password|passwd|pwd|pw)",
    re.IGNORECASE,
)
_PASSWORD_SEPARATORS = ":：=-_ "
_PASSWORD_BRACKETS = {"【": "】", "[": "]"}


def strip_empty_folder_password_prefixes(folder_name: str) -> list[str]:
    """Keep the original candidate and add a candidate without its label."""
    original = password_from_empty_folder(folder_name)
    if not original:
        return []

    candidate = original
    closing = _PASSWORD_BRACKETS.get(candidate[0])
    if closing and candidate.endswith(closing):
        candidate = candidate[1:-1].strip()
    prefix = _EMPTY_FOLDER_PREFIX.match(candidate)
    if prefix is None:
        return [original]

    candidate = candidate[prefix.end():].lstrip(_PASSWORD_SEPARATORS)
    while candidate and candidate[0] in _PASSWORD_BRACKETS:
        closing = _PASSWORD_BRACKETS[candidate[0]]
        candidate = candidate[1:].strip()
        if candidate.endswith(closing):
            candidate = candidate[:-1].rstrip()
    if candidate.endswith(tuple(_PASSWORD_BRACKETS.values())):
        candidate = candidate[:-1].rstrip()
    return list(dict.fromkeys(value for value in (original, candidate) if value))


def password_from_empty_folder(folder_name: str) -> str:
    """把空文件夹名称保留为一个高优先级密码候选。"""
    return folder_name.strip()


def split_folder_name(folder_name: str) -> list[str]:
    """按常见分隔符拆分文件夹名称，作为后续密码候选。"""
    parts = re.split(r"[\s._\-]+", folder_name.strip())
    return [part for part in parts if part]
