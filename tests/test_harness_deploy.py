"""The harness deploy() must run every stage, not just the head."""

import pytest
import torch
from transformers import AutoModelForCausalLM, AutoTokenizer

from experiments.b1_ft_baselines import MODEL_ID, generate_reference


@pytest.mark.slow
def test_plain_deploy_matches_the_unsplit_model() -> None:
    prompt = "The quick brown fox"
    ids = AutoTokenizer.from_pretrained(MODEL_ID)(prompt, return_tensors="pt").input_ids
    model = AutoModelForCausalLM.from_pretrained(MODEL_ID)
    with torch.no_grad():
        want = model.generate(ids, max_new_tokens=8, do_sample=False)[0, ids.shape[1]:]
    got, _wall = generate_reference(prompt=prompt, max_tokens=8)
    assert got == want.tolist()
