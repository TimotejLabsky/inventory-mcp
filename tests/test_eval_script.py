"""scripts/eval_extraction.py with synthetic samples and a fake LLM."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from extraction_helpers import INVOICE_LINES, FakeLLM, extraction, text_pdf

SCRIPT = Path(__file__).parents[1] / "scripts" / "eval_extraction.py"
spec = importlib.util.spec_from_file_location("eval_extraction", SCRIPT)
evaluate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evaluate)

EXPECTED = {
    "vendor": "Example Shop", "invoice_no": "F2026001", "date": "2026-11-03", "total": 105,
    "items": [{"name": "Bits", "price": 10.01}, {"name": "Drill", "price": 89.99}],
}


def sample(directory: Path, name: str, expected: dict) -> None:
    (directory / f"{name}.pdf").write_bytes(text_pdf(*INVOICE_LINES))
    (directory / f"{name}.json").write_text(json.dumps(expected))


def test_scores_fields(tmp_path: Path, capsys) -> None:
    sample(tmp_path, "good", EXPECTED)
    assert evaluate.main([str(tmp_path)], FakeLLM(extraction()).client()) == 0
    assert "100.0%" in capsys.readouterr().out

    sample(tmp_path, "wrong", {**EXPECTED, "total": 1, "date": None, "vendor": "Y", "items": []})
    assert evaluate.main([str(tmp_path)], FakeLLM(extraction()).client()) == 1
    out = capsys.readouterr().out
    assert "wrong.pdf: 1/5" in out and "60.0%" in out


def test_failed_extraction_scores_zero(tmp_path: Path, capsys) -> None:
    sample(tmp_path, "null", {"vendor": None, "items": []})
    assert evaluate.main([str(tmp_path)], FakeLLM(401).client()) == 1
    assert "null.pdf: 0/2" in capsys.readouterr().out


def test_bad_sample_directory(tmp_path: Path) -> None:
    assert evaluate.main([str(tmp_path)]) == 2
    (tmp_path / "a.pdf").write_bytes(b"")
    assert evaluate.main([str(tmp_path)]) == 2
