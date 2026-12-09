from types import SimpleNamespace

from pydantic import BaseModel

from anchorline import db, llm
from anchorline.settings import reload


class Ping(BaseModel):
    answer: str


class FakeModels:
    def __init__(self):
        self.seen = []

    def generate_content(self, model, contents, config):
        self.seen.append(model)
        if model == "retired-model":
            raise RuntimeError("404 NOT_FOUND. This model is no longer available to new users.")
        um = SimpleNamespace(prompt_token_count=10, candidates_token_count=5, thoughts_token_count=0)
        return SimpleNamespace(parsed=Ping(answer="OK"), text='{"answer":"OK"}', usage_metadata=um)


def test_retired_model_falls_back(monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_FAST_MODEL", "retired-model")
    reload()
    db.use_engine(f"sqlite:///{tmp_path/'t.db'}")
    fake = FakeModels()
    monkeypatch.setattr(llm, "_client", SimpleNamespace(models=fake))
    llm._unavailable.clear()
    out, cost = llm.call_json("t", "fast", "sys", "user", Ping)
    assert out.answer == "OK" and fake.seen == ["retired-model", "gemini-3.5-flash-lite"] and cost > 0
    llm._unavailable.clear()
    monkeypatch.setattr(llm, "_client", None)
