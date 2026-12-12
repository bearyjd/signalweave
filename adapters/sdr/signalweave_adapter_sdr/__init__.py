from .sim import SimSdr

__all__ = ["SimSdr", "SpectrumAdapter"]


def __getattr__(name: str):  # numpy is only needed by nodes that use the real SDR path
    if name == "SpectrumAdapter":
        from .spectrum import SpectrumAdapter

        return SpectrumAdapter
    raise AttributeError(name)
