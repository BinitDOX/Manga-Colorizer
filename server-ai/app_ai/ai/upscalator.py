import contextlib
import importlib
import pickle
import sys

import torch
import numpy as np
import cv2

from .networks.RRDBNet import Upscaler as ESRUpscaler
from .networks.aura_sr import Upscaler as GigaUpscaler, upscale_4x
from .utils import tile_process


class LegacyUnpickler(pickle.Unpickler):
    def find_class(self, module, name):

        if module.startswith("networks."):
            new_module_name = "app_ai.ai." + module

            try:
                target_module = importlib.import_module(new_module_name)
                return getattr(target_module, name)
            except Exception as e:
                print(f"Failed to remap {module}.{name} to {new_module_name}: {e}", file=sys.stderr)

        return super().find_class(module, name)


class MangaUpscaler:
    NATIVE_SCALE = 4

    def __init__(self, config):
        if config.device == 'cuda' and not torch.cuda.is_available():
            print("[-] CUDA not available, using CPU.")
            self.device = 'cpu'
        else:
            self.device = config.device

        self.tile_size = config.upscaler_tile_size
        self.tile_pad = config.tile_pad
        self.use_fp16 = bool(getattr(config, 'use_fp16', False)) and self.device == 'cuda'

        if config.upscaler_type == 'GigaGAN':
            self.model = GigaUpscaler().to(self.device)
        else:
            self.model = ESRUpscaler().to(self.device)

        original_unpickler = pickle.Unpickler
        pickle.Unpickler = LegacyUnpickler

        try:
            with open(config.upscaler_path, 'rb') as f:
                model_or_chkpt = torch.load(f, map_location=self.device, weights_only=False)
        finally:
            pickle.Unpickler = original_unpickler

        if config.upscaler_path.endswith(".pt"):
            self.model.generator = model_or_chkpt
        else:
            self.model.generator.load_state_dict(model_or_chkpt, strict=True)

        self.model = self.model.eval()

    def _autocast(self):
        if self.use_fp16:
            return torch.autocast(device_type='cuda', dtype=torch.float16)
        return contextlib.nullcontext()

    def upscale(self, image, scale):
        """
        Upscales an HWC float32 [0, 1] RGB image. Both networks are native x4;
        for scale=2 the x4 result is downsampled (previously the tile code
        assumed the network itself output x2, which garbled the image).
        """
        if image.shape[2] == 4:
            image = image[:, :, :3]  # Discard the alpha channel

        with torch.inference_mode():
            if isinstance(self.model, GigaUpscaler):
                result = upscale_4x(image, self.model)
            else:
                img_tensor = torch.from_numpy(np.ascontiguousarray(image)).to(self.device)
                x = img_tensor.permute(2, 0, 1).unsqueeze(0)
                with self._autocast():
                    if self.tile_size > 0:
                        out = tile_process(self.model, x, self.NATIVE_SCALE, self.tile_size, self.tile_pad)
                    else:
                        out = self.model(x)
                out = out.squeeze(0).float().clamp_(0, 1)
                result = (out.permute(1, 2, 0) * 255.0).round_().to(torch.uint8).cpu().numpy()

        if scale != self.NATIVE_SCALE:
            h, w = image.shape[0] * scale, image.shape[1] * scale
            result = cv2.resize(np.asarray(result), (w, h), interpolation=cv2.INTER_AREA)
        return result
