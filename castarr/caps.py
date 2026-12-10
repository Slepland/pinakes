"""Cosa sa fare l'ffmpeg installato (filtri ed encoder)."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from functools import lru_cache


@dataclass(frozen=True)
class Capabilities:
    filters: frozenset[str] = field(default_factory=frozenset)
    encoders: frozenset[str] = field(default_factory=frozenset)
    vulkan: bool = False          # driver Vulkan presenti (per libplacebo sulla GPU)

    @property
    def tonemap(self) -> bool:
        return "zscale" in self.filters and "tonemap" in self.filters

    @property
    def gpu_tonemap(self) -> bool:
        """HDR -> SDR sulla GPU (libplacebo su Vulkan): ~9 volte più veloce di zscale sulla CPU."""
        return self.vulkan and "libplacebo" in self.filters and "hwmap" in self.filters

    @property
    def gpu_scale(self) -> bool:
        return "scale_vaapi" in self.filters

    def has_encoder(self, name: str) -> bool:
        return name in self.encoders


ALL = Capabilities(
    filters=frozenset({"zscale", "tonemap", "scale"}),
    encoders=frozenset({"libx264", "libx265", "aac", "eac3", "mov_text", "srt",
                        "h264_qsv", "hevc_qsv", "h264_nvenc", "hevc_nvenc",
                        "h264_vaapi", "hevc_vaapi"}),
)


_FILTER_LINE = re.compile(r"^\s*[T.][S.][C.]?\s+(\S+)\s+\S*->\S*")
_ENCODER_LINE = re.compile(r"^\s*[VAS][F.][S.][X.][B.][D.]\s+([^=\s]\S*)")


def _names(output: str, pattern: re.Pattern) -> set[str]:
    """Nomi da `ffmpeg -filters` / `-encoders` (l'intestazione cambia tra versioni)."""
    return {m.group(1) for line in output.splitlines() if (m := pattern.match(line))}


@lru_cache(maxsize=4)
def detect(ffmpeg: str = "ffmpeg") -> Capabilities:
    def run(arg: str) -> str:
        try:
            return subprocess.run([ffmpeg, "-hide_banner", arg], capture_output=True,
                                  text=True, encoding="utf-8", errors="replace").stdout
        except FileNotFoundError:
            return ""

    import glob
    return Capabilities(
        filters=frozenset(_names(run("-filters"), _FILTER_LINE)),
        encoders=frozenset(_names(run("-encoders"), _ENCODER_LINE)),
        vulkan=bool(glob.glob("/usr/share/vulkan/icd.d/radeon_icd*.json")
                    or glob.glob("/usr/share/vulkan/icd.d/intel_icd*.json")),
    )
