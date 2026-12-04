"""Native ESM-C without dynamic Hugging Face code."""


def load(spec, *, checkpoint, revision, cache_dir, device, dtype):
    from transformers import EsmcModel, EsmcTokenizer

    options = dict(
        local_files_only=True, revision=revision, cache_dir=cache_dir, trust_remote_code=False,
    )
    tokenizer = EsmcTokenizer.from_pretrained(checkpoint, padding_side="right", **options)
    model = EsmcModel.from_pretrained(checkpoint, dtype=dtype, **options)
    return tokenizer, model.to(device).eval()
