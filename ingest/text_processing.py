from pathlib import Path

import jieba

CUSTOM_DICT = Path(__file__).with_name("custom_dict.txt")


def load_custom_dictionary() -> None:
    jieba.load_userdict(str(CUSTOM_DICT))


def tokenize_chinese(text: str) -> str:
    return " ".join(token for token in jieba.cut_for_search(text) if token.strip())
