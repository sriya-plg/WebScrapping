"""NGT (Cuda Cartage TMS) self-contained carrier plugin."""
from app.carriers.ngt.config import NGT_CONFIG, NgtConfig
from app.carriers.ngt.scraper import NgtCarrier

__all__ = ["NGT_CONFIG", "NgtCarrier", "NgtConfig"]
