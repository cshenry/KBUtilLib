"""Horizyn-1 target encoding of pooled ProtT5 vectors."""

import numpy as np


def encode(spec, verified_checkpoint, intermediate, device, n_embedded):
    matrix = np.full((len(intermediate), spec.embedding_dim), np.nan, dtype=np.float32)
    if not n_embedded:
        return matrix

    import torch
    from horizyn.lightning_module import HorizynLitModule

    model = HorizynLitModule.load_from_checkpoint(str(verified_checkpoint), map_location="cpu")
    model.eval()
    width = int(model.hparams["embedding_dim"])
    if width != spec.embedding_dim:
        raise ValueError(f"{spec.key}: expected embedding_dim {spec.embedding_dim}, checkpoint declares {width}")
    encoder = model.model.target_encoder.to(device=device, dtype=torch.float32)
    with torch.no_grad():
        for start in range(0, len(intermediate), 4096):
            batch = intermediate[start:start + 4096]
            finite = np.isfinite(batch).all(axis=1)
            if not finite.any():
                continue
            inputs = torch.from_numpy(batch[finite]).to(device)
            outputs = encoder(inputs)
            if outputs.shape != (len(inputs), width):
                raise ValueError(
                    f"{spec.key}: expected target encoder output shape {(len(inputs), width)}, "
                    f"got {tuple(outputs.shape)}"
                )
            matrix[start:start + len(batch)][finite] = outputs.cpu().numpy()
    return matrix
