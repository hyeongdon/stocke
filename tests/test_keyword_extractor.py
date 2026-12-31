"""뉴스 키워드 추출은 기본적으로 문장 임베딩을 쓰지 않는다."""
from core.config import Config
from utils.theme_keyword_rules import extract_keywords


def test_default_path_uses_kiwi_not_keybert(monkeypatch):
    monkeypatch.setattr(Config, "KEYWORD_USE_KEYBERT", False)
    calls = {"kiwi": 0, "bert": 0}

    def kiwi(texts, **kwargs):
        calls["kiwi"] += 1
        return [{"keyword": "HBM", "mention_count": 2}]

    def bert(texts, **kwargs):
        calls["bert"] += 1
        return [{"keyword": "원전", "mention_count": 1}]

    import utils.theme_keyword_keybert as keybert

    monkeypatch.setattr(keybert, "extract_keywords_kiwi_freq", kiwi)
    monkeypatch.setattr(keybert, "extract_keywords_keybert", bert)

    rows = extract_keywords(["HBM 수요가 늘었다"], top_n=5)
    assert calls == {"kiwi": 1, "bert": 0}
    assert rows[0]["keyword"] == "HBM"
