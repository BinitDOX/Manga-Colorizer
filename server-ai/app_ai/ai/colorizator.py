import contextlib

import torch
from torchvision.transforms import ToTensor
import numpy as np

from .networks.colorizer import Colorizer
from .utils import resize_pad, tile_process


_to_tensor = ToTensor()


class MangaColorizator:
    """
    Stateless colorizer wrapper.

    All per-request data (image, hint, padding) lives in local variables, so a
    single shared instance can safely serve several threads at once. Earlier
    versions stored the current image on `self`, which let concurrent jobs
    overwrite each other's input and return another user's page.
    """

    def __init__(self, config):
        if config.device == 'cuda' and not torch.cuda.is_available():
            print("[-] CUDA not available, using CPU.")
            self.device = 'cpu'
        else:
            self.device = config.device

        self.tile_size = config.colorizer_tile_size
        self.tile_pad = config.tile_pad
        self.use_fp16 = bool(getattr(config, 'use_fp16', False)) and self.device == 'cuda'

        self.model = Colorizer().to(self.device)
        state_dict = torch.load(config.colorizer_path, map_location=self.device)
        self.model.generator.load_state_dict(state_dict)
        self.model = self.model.eval()

        self.scale = 1

    def _autocast(self):
        if self.use_fp16:
            return torch.autocast(device_type='cuda', dtype=torch.float16)
        return contextlib.nullcontext()

    def colorize_image(self, image: np.ndarray, size: int = 576,
                       hint: np.ndarray | None = None, mask: np.ndarray | None = None) -> np.ndarray:
        """
        Colorizes one image. `image` is HWC float32 in [0, 1].
        Optional `hint` (HWC RGB) and `mask` (HW) give color hints.
        Returns an HWC uint8 RGB image (padding removed).
        """
        if size % 32 != 0:
            raise RuntimeError("[-] Size is not divisible by 32")

        resized, pad = resize_pad(image, size)
        img_t = _to_tensor(resized).unsqueeze(0).to(self.device)

        if hint is not None and mask is not None:
            hint_t = self._build_hint(hint, mask).to(self.device)
        else:
            hint_t = torch.zeros(1, 4, img_t.shape[2], img_t.shape[3], device=self.device)

        with torch.inference_mode(), self._autocast():
            x = torch.cat([img_t, hint_t], 1)
            if self.tile_size > 0:
                fake_color = tile_process(self.model, x, self.scale, self.tile_size, self.tile_pad)
            else:
                fake_color, _ = self.model(x)
            result = fake_color[0].float().permute(1, 2, 0) * 0.5 + 0.5
            if pad[0] != 0:
                result = result[:-pad[0]]
            if pad[1] != 0:
                result = result[:, :-pad[1]]
            result = (result.clamp_(0, 1) * 255.0).round_().to(torch.uint8)

        return result.cpu().numpy()

    @staticmethod
    def _build_hint(hint: np.ndarray, mask: np.ndarray) -> torch.Tensor:
        if issubclass(hint.dtype.type, np.integer):
            hint = hint.astype('float32') / 255
        hint = (hint - 0.5) / 0.5
        hint_t = torch.from_numpy(np.ascontiguousarray(hint)).float().permute(2, 0, 1)
        mask_t = torch.from_numpy(np.expand_dims(mask, 0).astype('float32'))
        return torch.cat([hint_t * mask_t, mask_t], 0).unsqueeze(0)
