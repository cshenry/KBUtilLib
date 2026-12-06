"""Explicit Hugging Face encoders for ESM2 and ProtT5."""


def load(spec, *, checkpoint, revision, cache_dir, device, dtype):
    if spec.model_class == "EsmModel":
        from transformers import EsmModel, EsmTokenizer

        model_class, tokenizer_class = EsmModel, EsmTokenizer
    elif spec.model_class == "T5EncoderModel":
        from transformers import T5EncoderModel, T5Tokenizer

        model_class, tokenizer_class = T5EncoderModel, T5Tokenizer
    else:
        raise ValueError(f"{spec.key}: unknown encoder class {spec.model_class}")
    options = dict(local_files_only=True, revision=revision, cache_dir=cache_dir, trust_remote_code=False)
    tokenizer_options = {"do_lower_case": False} if spec.model_class == "T5EncoderModel" else {}
    tokenizer = tokenizer_class.from_pretrained(
        checkpoint, padding_side="right", **tokenizer_options, **options,
    )
    model = model_class.from_pretrained(checkpoint, torch_dtype=dtype, **options)
    return tokenizer, model.to(device).eval()


def pre_tokenise(spec, text):
    if spec.pre_tokenise == "uzob_spaced":
        return " ".join(text.translate(str.maketrans("UZOB", "XXXX")))
    return text
